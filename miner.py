"""miner.py - MinerManager: config generation, start/stop/restart/adopt, bzminer API client, GPU state merge.

Threading model: one lock (`_lock`) guards manager state; `_op_lock` serialises start/stop/restart/apply
operations (which do network + process work outside `_lock`). The poll thread refreshes the cached merge every
2 s; `state_doc()` only reads the cache and never touches the network.
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
import subprocess
import threading
import time
import urllib.request

import gpu as gpumod
from live import LiveRate
from settings import GPU_DEFAULT, SettingsError, atomic_write_json, deep_merge, normalize_gpu_entry

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0)
AFTERBURNER_SETTLE_S = 4.0  # Afterburner applies within ~1-2 s; then the mining cards' OC is re-asserted

POLL_INTERVAL_S = 2.0
START_TIMEOUT_S = 60.0
API_TIMEOUT_S = 2.0
OC_RESET_SETTLE_S = 1.5
TERMINATE_WAIT_S = 10.0

FALLBACK_RANGES = {"core_offset": [-1000, 1000], "mem_offset": [-2000, 6000], "power_w": [50, 1000]}
STATES = ("stopped", "starting", "mining", "stopping", "faulted")


class MinerError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ---- JSONC ------------------------------------------------------------------------------------------
def strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments outside strings, then trailing commas before } or ]."""
    out = []
    i, n = 0, len(text)
    in_str = False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        out.append(c)
        i += 1
    s = "".join(out)
    # trailing commas (string-aware second pass)
    res = []
    i, n = 0, len(s)
    in_str = False
    while i < n:
        c = s[i]
        if in_str:
            res.append(c)
            if c == "\\" and i + 1 < n:
                res.append(s[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            res.append(c)
            i += 1
            continue
        if c == ",":
            j = i + 1
            while j < n and s[j] in " \t\r\n":
                j += 1
            if j < n and s[j] in "}]":
                i += 1
                continue
        res.append(c)
        i += 1
    return "".join(res)


def parse_jsonc(text: str):
    if text.startswith("﻿"):
        text = text[1:]
    return json.loads(strip_jsonc(text))


# ---- config generation --------------------------------------------------------------------------------
def fan_speed_string(fan: dict) -> str:
    mode = (fan or {}).get("mode", "auto")
    if mode == "fixed":
        return str(int(fan.get("pct", 70)))
    if mode == "target":
        return f"t:{int(fan.get('target_c', 70))}[{int(fan.get('min_pct', 40))}-{int(fan.get('max_pct', 100))}]"
    return ""


def generate_config(template: dict, settings: dict, names: dict | None = None) -> dict:
    """Template (parsed config.txt) + settings -> the bzminer config document."""
    cfg = copy.deepcopy(template) if isinstance(template, dict) else {}
    names = names or {}
    cfg["http_enabled"] = True
    cfg["http_address"] = "127.0.0.1"
    cfg["http_port"] = int(settings["bzminer_http_port"])
    cfg["cpu_metrics"] = False
    cfg["dmon"] = False
    cfg["benchmark_diff"] = 0
    cfg["device_types"] = {"nvidia": True, "amd": False, "intel": False, "cpu": False}
    cfg["safety"] = deep_merge(cfg.get("safety") or {}, {"max_temp_c": int(settings["safety"]["max_temp_c"]),
                                                          "sustain_s": int(settings["safety"]["sustain_s"])})
    pool = settings["pool"]
    cfg["pools"] = [{
        "url": pool["url"], "wallet": settings["wallet"], "worker": settings["worker"], "pass": pool.get("pass", "x"),
        "algo": pool.get("algo", "pearl"), "ssl_verify": False, "user": "", "devices": "", "cpu_threads": 0,
        "cpu_affinity": "", "proxy_port": 0,
    }]
    cfg.pop("pool", None)  # omit = every entry in pools[] ([] would be monitoring mode)
    cfg["force_algo"] = ""
    cfg["device_select"] = ""
    cfg["oc"] = {"power_limit": "", "core_clock_offset": "", "memory_clock_offset": "", "lock_core_clock": "",
                 "lock_memory_clock": "", "fan_speed": "", "reset": False}
    log = cfg.get("log") if isinstance(cfg.get("log"), dict) else {}
    log["file"] = ""
    cfg["log"] = log
    devices = []
    for pci in sorted(settings["gpus"]):
        g = settings["gpus"][pci]
        devices.append({
            "pci": pci,
            "name": names.get(pci) or g.get("label") or pci,
            "enabled": bool(g.get("enabled", True)),
            "intensity": 0,
            "core_clock_offset": str(int(g.get("core_offset") or 0)),
            "memory_clock_offset": str(int(g.get("mem_offset") or 0)),
            "power_limit": "" if g.get("power_w") is None else str(int(g["power_w"])),
            "lock_core_clock": "0",
            "lock_memory_clock": str(int(g["mem_lock_mhz"])) if g.get("mem_lock_mhz") else "",
            "fan_speed": fan_speed_string(g.get("fan")),
        })
    cfg["devices"] = devices
    return cfg


# ---- validation ---------------------------------------------------------------------------------------
def _in_range(v, rng, name):
    if rng and len(rng) == 2 and rng[0] is not None and rng[1] is not None:
        if v < rng[0] or v > rng[1]:
            raise MinerError(f"{name} {v} is outside the allowed range {rng[0]}..{rng[1]}")


def validate_gpu_changes(changes: dict, ranges: dict) -> dict:
    """Validate a /api/gpu body against the card's ranges. Returns the normalised subset. Raises MinerError."""
    if not isinstance(changes, dict):
        raise MinerError("body must be an object")
    allowed = {"enabled", "power_w", "core_offset", "mem_offset", "mem_lock_mhz", "fan", "label"}
    unknown = set(changes) - allowed - {"restart"}
    if unknown:
        raise MinerError(f"unknown field(s): {', '.join(sorted(unknown))}")
    out = {}
    if "enabled" in changes:
        if not isinstance(changes["enabled"], bool):
            raise MinerError("enabled must be true/false")
        out["enabled"] = changes["enabled"]
    if "label" in changes:
        if not isinstance(changes["label"], str) or not changes["label"].strip():
            raise MinerError("label must be a non-empty string")
        out["label"] = changes["label"].strip()[:40]
    for key, rkey in (("power_w", "power_w"), ("core_offset", "core_offset"), ("mem_offset", "mem_offset")):
        if key in changes:
            v = changes[key]
            if v is None and key == "power_w":
                out[key] = None
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise MinerError(f"{key} must be a finite number")
            v = int(round(v))
            _in_range(v, (ranges or {}).get(rkey) or FALLBACK_RANGES[rkey], key)
            out[key] = v
    if "mem_lock_mhz" in changes:
        v = changes["mem_lock_mhz"]
        if v is None:
            v = 0
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 20000:
            raise MinerError("mem_lock_mhz must be 0 (unlocked) or a memory clock in MHz")
        out["mem_lock_mhz"] = int(round(v))
    if "fan" in changes:
        fan = changes["fan"]
        if not isinstance(fan, dict):
            raise MinerError("fan must be an object")
        mode = str(fan.get("mode", "")).lower()
        if mode not in ("auto", "fixed", "target"):
            raise MinerError("fan.mode must be auto, fixed or target")
        f = {"mode": mode}
        for k, lo, hi in (("pct", 0, 100), ("target_c", 30, 95), ("min_pct", 0, 100), ("max_pct", 0, 100)):
            if k in fan and fan[k] is not None:
                v = fan[k]
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                    raise MinerError(f"fan.{k} must be a finite number")
                v = int(round(v))
                if v < lo or v > hi:
                    raise MinerError(f"fan.{k} must be between {lo} and {hi}")
                f[k] = v
        if "min_pct" in f and "max_pct" in f and f["min_pct"] > f["max_pct"]:
            raise MinerError("fan.min_pct must be <= fan.max_pct")
        out["fan"] = f
    return out


# ---- process helpers (Windows) -------------------------------------------------------------------------
def find_pids_by_image(image: str) -> list[int]:
    """PIDs of every process named `image` via `tasklist /FI "IMAGENAME eq <image>" /FO CSV`."""
    try:
        cp = gpumod.run(["tasklist", "/FI", f"IMAGENAME eq {image}", "/FO", "CSV", "/NH"], timeout=15)
    except Exception:
        return []
    pids = []
    for line in cp.stdout.splitlines():
        parts = [p.strip().strip('"') for p in line.split('","')]
        if len(parts) >= 2 and parts[0].lower() == image.lower():
            try:
                pids.append(int(parts[1]))
            except ValueError:
                pass
    return pids


def find_bzminer_pids() -> list[int]:
    return find_pids_by_image("bzminer.exe")


def bzminer_parent_map() -> dict[int, int]:
    """pid -> parent pid for every bzminer.exe (PowerShell CIM; slow, used only at adopt/stop). {} on failure."""
    cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
           "Get-CimInstance Win32_Process -Filter \"name='bzminer.exe'\" | "
           "Select-Object ProcessId,ParentProcessId | ConvertTo-Json -Compress"]
    try:
        cp = gpumod.run(cmd, timeout=20)
        txt = cp.stdout.strip()
        if not txt:
            return {}
        data = json.loads(txt)
        if isinstance(data, dict):
            data = [data]
        return {int(d["ProcessId"]): int(d["ParentProcessId"]) for d in data}
    except Exception:
        return {}


def root_pid(pids: list[int], parents: dict[int, int]) -> int | None:
    if not pids:
        return None
    for p in sorted(pids):
        if parents.get(p) not in pids:
            return p
    return min(pids)


def taskkill(pid: int, tree: bool = False) -> bool:
    cmd = ["taskkill", "/PID", str(pid), "/F"] + (["/T"] if tree else [])
    try:
        cp = gpumod.run(cmd, timeout=15)
        return cp.returncode == 0
    except Exception:
        return False


# ---- bzminer HTTP API ----------------------------------------------------------------------------------
class BzApi:
    def __init__(self, port: int, timeout: float = API_TIMEOUT_S):
        self.port = int(port)
        self.timeout = timeout

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    def get(self, path: str):
        req = urllib.request.Request(self.base + path, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    def post(self, path: str, body: dict):
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=max(self.timeout, 5.0)) as r:
            raw = r.read().decode("utf-8", "replace")
            try:
                return json.loads(raw) if raw.strip() else {}
            except ValueError:
                return {"raw": raw}

    def oc(self, body: dict):
        return self.post("/api/oc", body)


# ---- helpers -------------------------------------------------------------------------------------------
def _ev(extra: dict | None, key: str):
    v = (extra or {}).get(key)
    if isinstance(v, dict):
        return v.get("value")
    return v


def _first(*vals):
    for v in vals:
        if v is not None:
            return v
    return None


def _num(v, default=0):
    try:
        if v is None:
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


# ---- the manager ---------------------------------------------------------------------------------------
class MinerManager:
    NAME = "bzminer"   # shown in events; SrbMinerManager (srbminer.py) overrides the backend hooks below

    def __init__(self, settings, store, paths, log, *, api=None, clock=time.time, sleep=time.sleep,
                 smi_query=gpumod.query_nvidia_smi, smi_reset=gpumod.reset_card, popen=subprocess.Popen,
                 find_pids=find_bzminer_pids, parent_map=bzminer_parent_map, kill=taskkill,
                 other_pids=None):
        self.settings = settings
        self.store = store
        self.paths = paths
        self.log = log
        self.clock = clock
        self.sleep = sleep
        self.smi_query = smi_query
        self.smi_reset = smi_reset
        self.popen = popen
        self.find_pids = find_pids
        self.parent_map = parent_map
        self.kill = kill
        self.other_pids = other_pids or find_pids_by_image   # image name -> pids (the other miner, see start())
        self._api = api
        self.observe_only = False  # --observe: refuse every mutating operation (safe against a live rig)
        self._lock = threading.RLock()
        self._op_lock = threading.RLock()
        self.set_power = gpumod.set_power_limit
        self._pl_check_ts = 0.0       # power-limit guard (see _power_guard)
        self._stop_evt = threading.Event()
        self._thread = None
        # process / state
        self._state = "stopped"
        self._proc = None
        self._pid = None
        self._adopted = False
        self._since = None
        self._start_ts = None
        self._desired = "stopped"
        self._manual_start_ts = 0.0
        self._restart_reasons: list[str] = []
        self._last_exit = None
        self._version = None
        self._api_ok = False
        self._api_ok_ts = None
        self._api_fail_since = None
        self._pids_checked_ts = 0.0
        self._pids_cache: list[int] = []
        # PCI ids the running bzminer was launched with (None = unknown). A stop resets only these, so a card
        # that is not mining (gaming mode: the 5070 on an Afterburner OC) keeps its own settings.
        self._mining_pcis: set[str] | None = None
        self._ab_thread = None
        self._live = LiveRate()  # true 60 s hashrate from bzminer's since-start averages
        # cached merge
        self._gpus: list[dict] = []
        self._summary = self._empty_summary()
        self._pool = self._empty_pool()
        self._pool_difficulty = None
        self._names: dict[str, str] = {}
        self._ranges: dict[str, dict] = {}
        self._last_sample_ts = 0.0
        self._poll_count = 0
        self._load_ranges()

    # ---- small utilities ----------------------------------------------------------------------------
    @property
    def api(self) -> BzApi:
        if self._api is None:
            self._api = BzApi(self.settings.get()["bzminer_http_port"])
        return self._api

    @staticmethod
    def _empty_summary():
        return {"hashrate": 0.0, "avg_hashrate": 0.0, "accepted": 0, "rejected": 0, "stale": 0, "power_w": 0.0,
                "efficiency_hpw": 0.0}

    @staticmethod
    def _empty_pool(url=""):
        return {"connected": False, "url": url, "latency_ms": None, "difficulty": None, "height": None,
                "reconnects": 0}

    def event(self, level: str, source: str, message: str, data=None):
        try:
            self.store.add_event(level, source, message, data)
        except Exception:
            self.log.exception("event store failed")
        getattr(self.log, {"warn": "warning"}.get(level, level), self.log.info)("[%s] %s", source, message)

    def _load_ranges(self):
        try:
            if os.path.exists(self.paths.ranges):
                with open(self.paths.ranges, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self._ranges = data
                    for pci, r in data.items():
                        if r.get("name"):
                            self._names[pci] = r["name"]
        except Exception as e:
            self.log.warning("ranges.json unreadable: %s", e)

    def _save_ranges(self):
        try:
            with self._lock:
                snap = copy.deepcopy(self._ranges)
            atomic_write_json(self.paths.ranges, snap)
        except Exception as e:
            self.log.warning("ranges.json write failed: %s", e)

    def ranges_for(self, pci: str) -> dict:
        with self._lock:
            r = self._ranges.get(pci) or {}
        out = {k: list(r[k]) for k in ("core_offset", "mem_offset", "power_w") if r.get(k)}
        for k, v in FALLBACK_RANGES.items():
            out.setdefault(k, list(v))
        return out

    def power_default_for(self, pci: str):
        with self._lock:
            r = self._ranges.get(pci) or {}
            return r.get("power_default")

    def gpu_names(self) -> dict:
        with self._lock:
            return dict(self._names)

    def pool_difficulty(self):
        with self._lock:
            return self._pool_difficulty

    # ---- thread ----------------------------------------------------------------------------------------
    def start_threads(self):
        if self._thread:
            return
        self._thread = threading.Thread(target=self._poll_loop, name="miner-poll", daemon=True)
        self._thread.start()

    def stop_threads(self):
        self._stop_evt.set()

    def _power_guard(self, gpus, s, now):
        """Keep each mining card at its own power limit (2026-12-04). AI mode loads Afterburner's stock profile
        (5070 at 100% = 250 W) and that limit outlived the miner's own --gpu-plimit at the next start: the 5070 ran
        at ~215 W instead of 175 W for hours. Every 60 s, for cards that are mining with a set power_w, re-apply it
        with nvidia-smi if the live limit is off by more than 2 W. Cards not mining (gaming mode, AI) are left alone."""
        if now - self._pl_check_ts < 60:
            return
        self._pl_check_ts = now
        for g in gpus:
            if not g.get("mining"):
                continue
            want = ((s.get("gpus") or {}).get(g.get("pci")) or {}).get("power_w")
            have = _num(g.get("power_limit_w"))
            if not want or not have or abs(have - float(want)) <= 2:
                continue
            ok = False
            try:
                ok = self.set_power(g["pci"], want)
            except Exception:
                ok = False
            label = g.get("label") or g.get("pci")
            if ok:
                self.event("warn", "miner", f"{label} power limit was {have:.0f} W, set back to {int(want)} W")
            else:
                self.log.warning("power guard: couldn't set %s to %s W (live %s W)", label, want, have)

    def _poll_loop(self):
        while not self._stop_evt.is_set():
            t0 = self.clock()
            try:
                self.poll_once()
            except Exception:
                self.log.exception("poll loop error")
            dt = self.clock() - t0
            self._stop_evt.wait(max(0.2, POLL_INTERVAL_S - dt))

    # ---- process liveness ---------------------------------------------------------------------------
    def _bz_pids(self, max_age: float = 10.0) -> list[int]:
        now = self.clock()
        if now - self._pids_checked_ts > max_age:
            self._pids_cache = list(self.find_pids())
            self._pids_checked_ts = now
        return self._pids_cache

    def _process_alive(self, proc, pid, force_check=False) -> bool:
        if proc is not None:
            if proc.poll() is None:
                return True
            # supervisor gone; the worker might still be around, which we treat as alive only if the API answers
            return False
        if pid is None:
            return False
        return pid in self._bz_pids(0 if force_check else 10.0)

    # ---- polling -----------------------------------------------------------------------------------------
    def poll_once(self):
        now = self.clock()
        with self._lock:
            state, proc, pid, adopted = self._state, self._proc, self._pid, self._adopted
            self._poll_count += 1
        s = self.settings.get()
        if state == "stopping":
            return  # stop() owns the process right now
        running = pid is not None
        payload = None
        api_ok = False
        if running:
            api_ok, payload = self._fetch_api()
            alive = self._process_alive(proc, pid, force_check=not api_ok)
            if not alive and not api_ok:
                code = proc.poll() if proc is not None else None
                desired = None
                with self._lock:
                    if self._state != "stopping" and self._pid == pid:
                        self._last_exit = {"ts": now, "code": code, "reason": "process exited unexpectedly"
                                           if self._desired == "mining" else "process exited"}
                        self._state = "stopped"
                        self._proc = None
                        self._pid = None
                        self._adopted = False
                        self._since = None
                        self._api_ok = False
                        desired = self._desired
                if desired is not None:  # otherwise stop()/restart() already dealt with this process
                    self.event("error" if desired == "mining" else "info", "miner",
                               f"{self.NAME} process {pid} exited (code {code})")
                running = False
        if running and api_ok:
            merged = self._merge_api(payload, s)
            started = recovered = False
            with self._lock:
                # Only act on the process this poll iteration observed: a restart() may have swapped the pid
                # while our GETs were in flight, and the new process must not inherit the old one's verdict.
                if self._pid == pid:
                    self._api_ok = True
                    self._api_ok_ts = now
                    self._api_fail_since = None
                    if self._state == "starting":
                        self._state = "mining"
                        started = True
                    elif self._state == "faulted" and self._desired == "mining":
                        self._state = "mining"
                        recovered = True
            if started:
                self.event("info", "miner", f"{self.NAME} API is up; mining")
            if recovered:
                self.event("warn", "miner", f"{self.NAME} API answered after the miner was marked faulted; back to mining")
        else:
            rows = self.smi_query()
            merged = self._merge_stopped(rows, s, running=running)
            failed_start = False
            with self._lock:
                if self._pid == pid:
                    self._api_ok = False
                    if running:
                        if self._api_fail_since is None:
                            self._api_fail_since = now
                        if self._state == "starting" and self._start_ts and now - self._start_ts > START_TIMEOUT_S:
                            self._state = "faulted"
                            failed_start = True
                    else:
                        self._api_fail_since = None
            if failed_start:
                self.event("error", "miner", f"{self.NAME} did not answer on its API within {int(START_TIMEOUT_S)} s"
                                             " after start; marked faulted")
        gpus, summary, pool = merged
        with self._lock:
            if self._state == "stopping" or (running and self._pid != pid):
                return  # stop()/restart() took over while we were polling; our merge describes a dead process
            self._gpus = gpus
            self._summary = summary
            self._pool = pool
            self._pool_difficulty = pool.get("difficulty") if pool.get("connected") else self._pool_difficulty
            state_now = self._state
        if running and api_ok:
            self._power_guard(gpus, s, now)
        # sampling + pruning
        interval = int(s["history"]["sample_interval_s"])
        if now - self._last_sample_ts >= interval:
            self._last_sample_ts = now
            try:
                power = summary["power_w"] if (running and api_ok) else sum(_num(g.get("power_w")) for g in gpus)
                self.store.sample([g for g in gpus if g.get("present")], summary["hashrate"], power,
                                  state_now == "mining", ts=now)
                self.store.prune(s["history"]["retention_days"])
            except Exception:
                self.log.exception("history sample failed")

    # ---- backend hooks (bzminer here; srbminer.py overrides them) ---------------------------------------
    def _fetch_api(self):
        """Read the running miner's API. Returns (api_ok, payload for _merge_api)."""
        try:
            snap = self.api.get("/api/snapshot")
        except Exception:
            return False, None
        if not (isinstance(snap, dict) and "devices" in snap):
            return False, None
        try:
            gpus_doc = self.api.get("/api/gpus")
        except Exception:
            gpus_doc = None
        try:
            oc_doc = self.api.get("/api/oc")
        except Exception:
            oc_doc = None
        if self._version is None:
            try:
                st = self.api.get("/status")
                with self._lock:
                    self._version = st.get("bzminer_version")
            except Exception:
                pass
        return True, (snap, gpus_doc, oc_doc)

    def _merge_api(self, payload, s: dict):
        snap, gpus_doc, oc_doc = payload
        return self._merge_running(snap, gpus_doc, oc_doc, s)

    def _probe_running(self):
        """For adopt(): (uptime_s, PCI ids the running miner owns). Raises when its API does not answer."""
        snap = self.api.get("/api/snapshot")
        if not isinstance(snap, dict) or "devices" not in snap:
            raise ValueError("no snapshot")
        uptime = _num((snap.get("summary") or {}).get("uptime_s"))
        owned = {gpumod.normalize_pci(str(d.get("pci_id"))) for d in (snap.get("devices") or [])
                 if isinstance(d, dict) and d.get("pci_id")}
        return uptime, owned

    def _miner_exe(self, s: dict) -> str:
        return os.path.join(s["bzminer_dir"], "bzminer.exe")

    OTHER_MINERS = ("SRBMiner-MULTI.exe",)   # never mine the same cards twice: killed before a start

    def _kill_other_miners(self, source: str):
        for image in self.OTHER_MINERS:
            pids = self.other_pids(image)
            for p in pids:
                self.kill(p, tree=True)
            if pids:
                self.event("warn", source, f"start: stopped {image} (pids {pids}) so it does not mine the same cards")

    def _launch_spec(self, s: dict, enabled: list):
        """(argv, cwd, env or None) for the miner process. For bzminer: write the config file first."""
        self.write_config(s)
        return [self._miner_exe(s), "--config", self.paths.bz_config], s["bzminer_dir"], None

    # ---- merge --------------------------------------------------------------------------------------------
    def _settings_entry(self, s: dict, pci: str, name: str) -> dict:
        g = s["gpus"].get(pci)
        if g is not None:
            return g
        # new card: register a default entry
        try:
            def add(d):
                d["gpus"].setdefault(pci, normalize_gpu_entry(copy.deepcopy(GPU_DEFAULT), name or pci))
            new = self.settings.mutate(add)
            s["gpus"] = new["gpus"]
            self.event("info", "system", f"new GPU {pci} ({name}) registered with default settings")
            return new["gpus"][pci]
        except Exception:
            self.log.exception("could not register new GPU %s", pci)
            return normalize_gpu_entry(copy.deepcopy(GPU_DEFAULT), name or pci)

    def _update_ranges(self, pci: str, name: str | None, oc_dev: dict | None, power_default, smi_row=None):
        changed = False
        with self._lock:
            r = self._ranges.setdefault(pci, {})
            if name and r.get("name") != name:
                r["name"] = name
                self._names[pci] = name
                changed = True
            if oc_dev:
                for key, src in (("core_offset", "core_offset_mhz"), ("mem_offset", "mem_offset_mhz"),
                                 ("power_w", "power_limit_w")):
                    f = oc_dev.get(src) or {}
                    if f.get("min") is not None and f.get("max") is not None:
                        rng = [int(round(f["min"])), int(round(f["max"]))]
                        if r.get(key) != rng:
                            r[key] = rng
                            changed = True
            elif smi_row and smi_row.get("power_min_w") and smi_row.get("power_max_w"):
                rng = [int(round(smi_row["power_min_w"])), int(round(smi_row["power_max_w"]))]
                if r.get("power_w") != rng:
                    r["power_w"] = rng
                    changed = True
            if power_default and r.get("power_default") != int(round(power_default)):
                r["power_default"] = int(round(power_default))
                changed = True
        if changed:
            self._save_ranges()

    def _merge_running(self, snap: dict, gpus_doc, oc_doc, s: dict):
        devs = {}
        for d in snap.get("devices") or []:
            if d.get("backend") == "remote" or not d.get("pci_id"):
                continue
            devs[gpumod.normalize_pci(d["pci_id"])] = d
        inv = {}
        for g in (gpus_doc or {}).get("gpus") or []:
            if str(g.get("vendor", "")).lower() == "nvidia" and g.get("pci"):
                inv[gpumod.normalize_pci(g["pci"])] = g
        oc = {}
        for d in (oc_doc or {}).get("devices") or []:
            if d.get("pci_id"):
                oc[gpumod.normalize_pci(d["pci_id"])] = d
        order = []
        for pci in list(devs) + list(inv) + list(s["gpus"]):
            if pci not in order:
                order.append(pci)

        def sort_key(p):
            d = devs.get(p) or inv.get(p) or {}
            return (0 if p in devs or p in inv else 1, _num(d.get("index"), 99), p)

        order.sort(key=sort_key)
        gpus = []
        for pci in order:
            try:
                gpus.append(self._running_entry(pci, devs.get(pci), inv.get(pci), oc.get(pci), s))
            except Exception:
                # one malformed device document must not take the whole merge (and the state machine) down
                self.log.exception("could not merge device %s", pci)
                sg = s["gpus"].get(pci) or normalize_gpu_entry(copy.deepcopy(GPU_DEFAULT), pci)
                gpus.append(dict(self._blank_entry(pci, len(gpus), self._names.get(pci), sg, self.ranges_for(pci)),
                                 present=True, status="unparsable device data", source="bzminer"))
        sm = snap.get("summary") or {}
        power = _num(sm.get("power_w"))
        hashrate = _num(sm.get("total_hashrate"))
        summary = {"hashrate": hashrate, "avg_hashrate": _num(sm.get("avg_hashrate")),
                   "accepted": int(_num(sm.get("accepted"))), "rejected": int(_num(sm.get("rejected"))),
                   "stale": int(_num(sm.get("stale"))), "power_w": power,
                   "efficiency_hpw": (hashrate / power) if power > 0 else 0.0, "uptime_s": int(_num(sm.get("uptime_s")))}
        pools = snap.get("pools") or []
        p0 = pools[0] if pools and isinstance(pools[0], dict) else {}
        pool = {"connected": bool(p0.get("connected")), "url": p0.get("url") or s["pool"]["url"],
                "latency_ms": p0.get("latency_ms"), "difficulty": p0.get("difficulty"), "height": p0.get("height"),
                "reconnects": int(_num(p0.get("reconnects")))}
        # live (60 s) hashrate: bzminer's own numbers are since-start averages and wrap after ~38 h
        up = summary["uptime_s"]
        for g in gpus:
            g["live_hashrate"] = self._live.update(g["pci"], up, g.get("avg_hashrate")) if g.get("mining") else None
        summary["live_hashrate"] = self._live.update("total", up, summary["avg_hashrate"])
        return gpus, summary, pool

    def _running_entry(self, pci: str, d, g, o, s: dict) -> dict:
        name = _first((d or {}).get("name"), (g or {}).get("name"), self._names.get(pci))
        sg = self._settings_entry(s, pci, name)
        ex = (d or {}).get("extra") or {}
        gx = (g or {}).get("extra") or {}
        pdef = _first(_ev(ex, "power.limit.default"), _ev(gx, "power.limit.default"))
        self._update_ranges(pci, name, o, pdef)
        ranges = self.ranges_for(pci)
        perf = sorted({k[len("perf.limit."):] for k in list(ex) + list(gx)
                       if k.startswith("perf.limit.") and _num(_first(_ev(ex, k), _ev(gx, k)))})
        entry = {
            "pci": pci, "index": _first((d or {}).get("index"), (g or {}).get("index")), "name": name,
            "label": sg.get("label") or name or pci, "present": bool(d or g), "enabled": bool(sg.get("enabled")),
            "mining": bool((d or {}).get("mining")) if d else False,
            "status": (d or {}).get("status") if d else ("Disabled" if not sg.get("enabled") else "Idle") if g else "Missing",
            "source": "bzminer",
            "hashrate": _num((d or {}).get("hashrate")), "avg_hashrate": _num((d or {}).get("avg_hashrate")),
            "pool_hashrate": _num((d or {}).get("pool_hashrate")),
            "accepted": int(_num((d or {}).get("accepted"))), "rejected": int(_num((d or {}).get("rejected"))),
            "stale": int(_num((d or {}).get("stale"))),
            "temp_c": _first((d or {}).get("temp_c"), (g or {}).get("core_temp_c")),
            "mem_temp_c": _first(_ev(ex, "temp.mem"), (g or {}).get("mem_temp_c"), _ev(gx, "temp.mem")),
            "hotspot_c": _first((d or {}).get("hotspot_c"), (g or {}).get("hotspot_temp_c")),
            "temp_limit_c": _first(_ev(ex, "temp.limit.gpu"), _ev(gx, "temp.limit.gpu")),
            "power_w": _first((d or {}).get("power_w"), (g or {}).get("power_w")),
            "power_limit_w": _first(_ev(ex, "power.limit.current"), _ev(gx, "power.limit.current"),
                                    ((o or {}).get("power_limit_w") or {}).get("value")),
            "power_min_w": _first(_ev(ex, "power.limit.min"), _ev(gx, "power.limit.min"), ranges["power_w"][0]),
            "power_max_w": _first(_ev(ex, "power.limit.max"), _ev(gx, "power.limit.max"), ranges["power_w"][1]),
            "power_default_w": _first(pdef, self.power_default_for(pci)),
            "fan_pct": _first((d or {}).get("fan_pct"), (g or {}).get("fan_pct"), _ev(ex, "fan.0")),
            "fan_rpm": _first(_ev(ex, "fan.0.rpm"), _ev(gx, "fan.0.rpm")),
            "fan_auto": (sg.get("fan") or {}).get("mode") == "auto",
            "core_mhz": _first((d or {}).get("core_mhz"), (g or {}).get("core_clock_mhz")),
            "mem_mhz": _first((d or {}).get("mem_mhz"), (g or {}).get("mem_clock_mhz")),
            "core_offset": _first(_ev(ex, "clock.core_offset"), (g or {}).get("core_clk_offset"),
                                  ((o or {}).get("core_offset_mhz") or {}).get("value"), 0),
            "mem_offset": _first(_ev(ex, "clock.mem_offset"), (g or {}).get("mem_clk_offset"),
                                 ((o or {}).get("mem_offset_mhz") or {}).get("value"), 0),
            "voltage_mv": (lambda v: round(_num(v) * 1000.0) if v is not None else None)(
                _first(_ev(ex, "voltage.core"), _ev(gx, "voltage.core"))),
            "util_pct": _first((d or {}).get("util_pct"), (g or {}).get("core_usage_pct")),
            "vram_used_mb": _first(_ev(ex, "memory.dedicated.used"), _ev(gx, "memory.dedicated.used")),
            "vram_total_mb": _first(_ev(ex, "memory.dedicated.total"), _ev(gx, "memory.dedicated.total")),
            "perf_limits": perf,
            "pcie": {"gen": _first(_ev(ex, "pcie.gen"), (g or {}).get("pcie_gen")),
                     "width": _first(_ev(ex, "pcie.width"), (g or {}).get("pcie_width"))},
            "ranges": ranges,
            "settings": sg,
        }
        return entry

    @staticmethod
    def _blank_entry(pci: str, index: int, name, sg: dict, ranges: dict) -> dict:
        return {
            "pci": pci, "index": index, "name": name, "label": sg.get("label") or name or pci, "present": False,
            "enabled": bool(sg.get("enabled")), "mining": False, "status": "Missing", "source": "nvidia-smi",
            "hashrate": 0.0, "avg_hashrate": 0.0, "pool_hashrate": 0.0, "accepted": 0, "rejected": 0, "stale": 0,
            "temp_c": None, "mem_temp_c": None, "hotspot_c": None, "temp_limit_c": None,
            "power_w": None, "power_limit_w": None, "power_min_w": ranges["power_w"][0],
            "power_max_w": ranges["power_w"][1], "power_default_w": None, "fan_pct": None, "fan_rpm": None,
            "fan_auto": (sg.get("fan") or {}).get("mode") == "auto", "core_mhz": None, "mem_mhz": None,
            "core_offset": 0, "mem_offset": 0, "voltage_mv": None, "util_pct": None, "vram_used_mb": None,
            "vram_total_mb": None, "perf_limits": [], "pcie": {"gen": None, "width": None},
            "ranges": ranges, "settings": sg,
        }

    def _merge_stopped(self, rows: list[dict], s: dict, running: bool = False):
        by_pci = {r["pci"]: r for r in rows}
        order = list(by_pci) + [p for p in s["gpus"] if p not in by_pci]
        gpus = []
        for i, pci in enumerate(order):
            r = by_pci.get(pci)
            name = _first((r or {}).get("name"), self._names.get(pci))
            sg = self._settings_entry(s, pci, name)
            if r:
                self._update_ranges(pci, name, None, r.get("power_default_w"), smi_row=r)
            ranges = self.ranges_for(pci)
            status = "Missing" if not r else ("API down" if running else "Idle")
            entry = {
                "pci": pci, "index": i, "name": name, "label": sg.get("label") or name or pci, "present": bool(r),
                "enabled": bool(sg.get("enabled")), "mining": False, "status": status, "source": "nvidia-smi",
                "hashrate": 0.0, "avg_hashrate": 0.0, "pool_hashrate": 0.0, "accepted": 0, "rejected": 0, "stale": 0,
                "temp_c": (r or {}).get("temp_c"), "mem_temp_c": None, "hotspot_c": None, "temp_limit_c": None,
                "power_w": (r or {}).get("power_w"), "power_limit_w": (r or {}).get("power_limit_w"),
                "power_min_w": _first((r or {}).get("power_min_w"), ranges["power_w"][0]),
                "power_max_w": _first((r or {}).get("power_max_w"), ranges["power_w"][1]),
                "power_default_w": _first((r or {}).get("power_default_w"), self.power_default_for(pci)),
                "fan_pct": (r or {}).get("fan_pct"), "fan_rpm": None,
                "fan_auto": (sg.get("fan") or {}).get("mode") == "auto",
                "core_mhz": (r or {}).get("core_mhz"), "mem_mhz": (r or {}).get("mem_mhz"),
                "core_offset": 0, "mem_offset": 0, "voltage_mv": None,
                "util_pct": (r or {}).get("util_pct"), "vram_used_mb": (r or {}).get("vram_used_mb"),
                "vram_total_mb": (r or {}).get("vram_total_mb"), "perf_limits": [], "pcie": {"gen": None, "width": None},
                "ranges": ranges, "settings": sg,
            }
            gpus.append(entry)
        summary = self._empty_summary()
        summary["power_w"] = sum(_num(g.get("power_w")) for g in gpus)
        return gpus, summary, self._empty_pool(s["pool"]["url"])

    # ---- documents -----------------------------------------------------------------------------------------
    def state_doc(self, now=None) -> dict:
        now = now if now is not None else self.clock()
        with self._lock:
            running = self._pid is not None and self._state != "stopped"
            miner = {
                "state": self._state, "name": self.NAME, "running": running, "pid": self._pid if running else None,
                "since": self._since if running else None,
                "uptime_s": int(now - self._since) if (running and self._since) else 0,
                "version": self._version, "adopted": bool(self._adopted and running),
                "restart_required": bool(self._restart_reasons) and running,
                "restart_reasons": list(self._restart_reasons) if running else [],
                "last_exit": copy.deepcopy(self._last_exit), "desired": self._desired, "api_ok": self._api_ok,
            }
            return {"miner": miner, "summary": copy.deepcopy(self._summary), "pool": copy.deepcopy(self._pool),
                    "gpus": copy.deepcopy(self._gpus)}

    def observe(self) -> dict:
        """Cheap, lock-only view for the guardian."""
        with self._lock:
            return {
                "desired": self._desired, "state": self._state,
                "process_alive": self._pid is not None and self._state not in ("stopped",),
                "api_ok": self._api_ok, "api_fail_since": self._api_fail_since, "since": self._since,
                "manual_start_ts": self._manual_start_ts, "pool_connected": bool(self._pool.get("connected")),
                "gpus": [{"pci": g["pci"], "enabled": g["enabled"], "mining": g["mining"], "status": g.get("status"),
                          "hashrate": _num(g.get("hashrate")), "power_w": _num(g.get("power_w")),
                          "power_limit_w": _num(g.get("power_limit_w")), "live_hashrate": g.get("live_hashrate"),
                          "core_offset": (g.get("settings") or {}).get("core_offset"),
                          "mem_lock_mhz": (g.get("settings") or {}).get("mem_lock_mhz")} for g in self._gpus],
            }

    @property
    def running(self) -> bool:
        with self._lock:
            return self._pid is not None and self._state != "stopped"

    @property
    def desired(self) -> str:
        with self._lock:
            return self._desired

    # ---- adopt ----------------------------------------------------------------------------------------------
    def adopt(self) -> bool:
        with self._op_lock:
            pids = list(self.find_pids())
            if not pids:
                return False
            try:
                uptime, owned = self._probe_running()
            except Exception as e:
                self.log.info("%s is running (pids %s) but its API does not answer: %s", self.NAME, pids, e)
                return False
            root = root_pid(pids, self.parent_map())
            now = self.clock()
            with self._lock:
                self._proc = None
                self._pid = root
                self._adopted = True
                self._state = "mining"
                self._since = now - uptime if uptime > 0 else now
                self._start_ts = self._since
                self._desired = "mining"
                self._manual_start_ts = now
                self._restart_reasons = []
                self._api_ok = True
                self._api_ok_ts = now
                self._pids_cache = pids
                self._pids_checked_ts = now
                self._mining_pcis = owned or None
            self.event("info", "system", f"adopted running {self.NAME} (pid {root}, {len(pids)} process(es), up {int(uptime)} s)")
            try:
                self.poll_once()
            except Exception:
                self.log.exception("initial poll after adopt failed")
            return True

    # ---- start / stop / restart --------------------------------------------------------------------------
    def _read_template(self, bz_dir: str) -> dict:
        path = os.path.join(bz_dir, "config.txt")
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                t = parse_jsonc(f.read())
            return t if isinstance(t, dict) else {}
        except FileNotFoundError:
            self.log.warning("config.txt template missing at %s; generating from scratch", path)
            return {}
        except Exception as e:
            self.log.warning("config.txt template unparsable (%s); generating from scratch", e)
            return {}

    def write_config(self, s: dict | None = None) -> dict:
        s = s or self.settings.get()
        cfg = generate_config(self._read_template(s["bzminer_dir"]), s, self.gpu_names())
        atomic_write_json(self.paths.bz_config, cfg)
        return cfg

    def _guard_mutation(self, what: str):
        if self.observe_only:
            raise MinerError(f"{what} refused: server is in observe (read-only) mode", 403)

    def start(self, source: str = "user") -> str:
        self._guard_mutation("start")
        with self._op_lock:
            with self._lock:
                faulted_with_process = self._pid is not None and self._state == "faulted"
                if self._pid is not None and self._state not in ("stopped", "faulted"):
                    raise MinerError("miner is already running", 409)
            if faulted_with_process:
                # a faulted miner may still have a live (or half-dead) process tree: clear it before relaunching
                self.stop(source=source, keep_desired=True)
            s = self.settings.get()
            enabled = [p for p, g in s["gpus"].items() if g.get("enabled")]
            if not enabled:
                raise MinerError("no GPU is enabled", 409)
            exe = self._miner_exe(s)
            if not os.path.isfile(exe):
                raise MinerError(f"{os.path.basename(exe)} not found at {exe}", 500)
            # Never run two miners on the same cards: a bzminer we did not launch (or a leftover worker of a
            # previous one) is adopted when its API answers, otherwise killed before we launch ours.
            strays = list(self.find_pids())
            if strays:
                if self.adopt():
                    self.event("warn", source, f"start: adopted an already running {self.NAME} instead (pids {strays})")
                    with self._lock:
                        if source != "guardian":
                            self._manual_start_ts = self.clock()
                    return "mining"
                self._kill_all_bzminer(strays)
                self.event("warn", source, f"start: killed {len(strays)} orphaned {self.NAME} process(es) that did not "
                                           f"answer on the API (pids {strays})")
            if not self.observe_only:
                self._kill_other_miners(source)
            argv, cwd, env = self._launch_spec(s, enabled)
            os.makedirs(self.paths.logs_dir, exist_ok=True)
            try:
                if os.path.exists(self.paths.bzminer_log):
                    os.replace(self.paths.bzminer_log, self.paths.bzminer_prev_log)
            except OSError as e:
                self.log.warning("could not rotate bzminer.log: %s", e)
            flags = CREATE_NEW_PROCESS_GROUP | (CREATE_NEW_CONSOLE if s["show_miner_console"] else CREATE_NO_WINDOW)
            logf = open(self.paths.bzminer_log, "wb")
            try:
                kw = {"env": env} if env else {}
                proc = self.popen(argv, cwd=cwd, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                  creationflags=flags, **kw)
            except Exception as e:
                logf.close()
                self.event("error", "miner", f"failed to launch {self.NAME}: {e}")
                raise MinerError(f"failed to launch {self.NAME}: {e}", 500)
            finally:
                try:
                    logf.close()  # the child holds its own handle
                except Exception:
                    pass
            now = self.clock()
            with self._lock:
                self._proc = proc
                self._pid = proc.pid
                self._adopted = False
                self._state = "starting"
                self._since = now
                self._start_ts = now
                self._desired = "mining"
                self._restart_reasons = []
                self._last_exit = None
                self._api_ok = False
                self._api_fail_since = None
                self._version = None
                self._mining_pcis = set(enabled)
                if source != "guardian":
                    self._manual_start_ts = now
            self.event("info", source if source in ("user", "guardian", "system") else "user",
                       f"{self.NAME} started (pid {proc.pid}, GPUs: {', '.join(enabled)})")
            return "starting"

    def _reset_targets(self) -> list:
        """(pci, default power) of the present cards a stop must reset: the ones this miner owns. Unknown -> all."""
        with self._lock:
            owned = set(self._mining_pcis or ())
            gpus = [(g["pci"], g.get("power_default_w") or (self._ranges.get(g["pci"]) or {}).get("power_default"))
                    for g in self._gpus if g.get("present")]
        return [t for t in gpus if not owned or t[0] in owned]

    def _oc_reset_via_api(self, targets=None):
        """POST /api/oc per owned card: offsets 0, fan auto, power default. Returns True if the API answered."""
        try:
            self.api.get("/api/snapshot")
        except Exception:
            return False
        for pci, pdef in (self._reset_targets() if targets is None else targets):
            body = {"pci_id": pci, "core_offset_mhz": 0, "mem_offset_mhz": 0, "mem_clock_mhz": 0, "fan_pct": "auto"}
            if pdef:
                body["power_limit_w"] = int(round(pdef))
            try:
                self.api.oc(body)
            except Exception as e:
                self.log.warning("OC reset %s failed: %s", pci, e)
        return True

    def stop(self, source: str = "user", keep_desired: bool = False) -> str:
        self._guard_mutation("stop")
        with self._op_lock:
            with self._lock:
                proc, pid, adopted = self._proc, self._pid, self._adopted
                if pid is None or self._state == "stopped":
                    if not keep_desired:
                        self._desired = "stopped"
                    self._state = "stopped"
                    self._proc = None
                    self._pid = None
                    return "stopped"
                self._state = "stopping"
            self.event("info", source, f"stopping {self.NAME} (pid {pid})")
            targets = self._reset_targets()  # only the cards this miner owns (gaming mode keeps the 5070's OC)
            # 1. reset OC through the API (a killed bzminer leaves offsets/fan/power on the cards)
            try:
                if self._oc_reset_via_api(targets):
                    self.sleep(OC_RESET_SETTLE_S)
            except Exception:
                self.log.exception("OC reset via API failed")
            # 2. terminate the process (tree). bzminer runs supervisor -> supervisor -> worker and the supervisor
            #    has a watchdog that respawns a killed worker, so after the root is gone every surviving
            #    bzminer.exe that was alive when we started stopping is killed too (this app owns the rig).
            tree = []
            live = set()
            try:
                parents = self.parent_map()
                live = set(self.find_pids())
                if parents:
                    tree = [p for p in live if self._descends(p, pid, parents)]
                else:
                    tree = [pid] if pid in live else []
            except Exception:
                tree = [pid]
            code = None
            try:
                if proc is not None:
                    proc.terminate()
                    try:
                        code = proc.wait(TERMINATE_WAIT_S)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        try:
                            code = proc.wait(5)
                        except subprocess.TimeoutExpired:
                            pass
                else:
                    self.kill(pid, tree=True)
                    deadline = self.clock() + TERMINATE_WAIT_S
                    for _ in range(int(TERMINATE_WAIT_S / 0.5)):
                        if self.clock() >= deadline or pid not in self.find_pids():
                            break
                        self.sleep(0.5)
                # leftovers of the tree (bzminer runs as supervisor -> worker), then anything else that survived
                self._kill_all_bzminer([p for p in tree if p != pid])
                leftovers = [p for p in self.find_pids() if p in live or p in tree or p == pid]
                if leftovers:
                    self.log.warning("%s processes survived terminate: %s; killing", self.NAME, leftovers)
                    self._kill_all_bzminer(leftovers)
            except Exception:
                self.log.exception("terminate failed")
            # 3. belt and braces: nvidia-smi power default + reset clocks on the same cards
            for pci, pdef in targets:
                try:
                    self.smi_reset(pci, pdef)
                except Exception:
                    pass
            now = self.clock()
            with self._lock:
                self._state = "stopped"
                self._proc = None
                self._pid = None
                self._adopted = False
                self._since = None
                self._api_ok = False
                self._api_fail_since = None
                self._mining_pcis = None
                self._restart_reasons = []
                self._last_exit = {"ts": now, "code": code, "reason": f"stopped by {source}"}
                if not keep_desired:
                    self._desired = "stopped"
                self._pids_checked_ts = 0.0
            self.event("info", source, f"{self.NAME} stopped; driver defaults restored")
            return "stopped"

    def _kill_all_bzminer(self, pids) -> None:
        """taskkill /T /F each pid that still exists (errors ignored)."""
        alive = set(self.find_pids())
        for p in pids:
            if p in alive:
                try:
                    self.kill(p, tree=True)
                except Exception:
                    pass
        with self._lock:
            self._pids_checked_ts = 0.0

    @staticmethod
    def _descends(p: int, root: int, parents: dict[int, int]) -> bool:
        seen = set()
        while p is not None and p not in seen:
            if p == root:
                return True
            seen.add(p)
            p = parents.get(p)
        return False

    def restart(self, reason: str = "", source: str = "user") -> str:
        self._guard_mutation("restart")
        with self._op_lock:
            self.event("info", source, f"restarting {self.NAME}{': ' + reason if reason else ''}")
            self.stop(source=source, keep_desired=True)
            return self.start(source=source)

    def set_faulted(self, reason: str):
        with self._lock:
            self._state = "faulted"
        self.event("error", "guardian", f"miner marked faulted: {reason}")

    def mark_restart_required(self, reason: str):
        with self._lock:
            if self._pid is not None and self._state != "stopped" and reason not in self._restart_reasons:
                self._restart_reasons.append(reason)
            return bool(self._restart_reasons)

    # ---- per-GPU changes ------------------------------------------------------------------------------------
    def apply_gpu(self, pci: str, changes: dict, restart: bool = False, source: str = "user") -> dict:
        self._guard_mutation("GPU change")
        with self._op_lock:
            pci = gpumod.normalize_pci(pci)
            s = self.settings.get()
            if pci not in s["gpus"]:
                raise MinerError(f"unknown GPU {pci}", 404)
            norm = validate_gpu_changes(changes, self.ranges_for(pci))
            old = s["gpus"][pci]
            new = deep_merge(old, norm)
            if "fan" in norm:
                new["fan"] = deep_merge(old.get("fan") or {}, norm["fan"])
            try:
                new = normalize_gpu_entry(new, old.get("label") or pci)
            except SettingsError as e:
                raise MinerError(str(e), 400)

            def save(d):
                d["gpus"][pci] = new
            self.settings.mutate(save)
            with self._lock:
                running = self._pid is not None and self._state not in ("stopped", "stopping")
                api_ok = self._api_ok
                mining_now = any(g["pci"] == pci and g.get("mining") for g in self._gpus)
            applied, reasons = [], []
            label = new.get("label") or pci
            if running:
                if "enabled" in norm and norm["enabled"] != old.get("enabled"):
                    reasons.append(f"GPU enable/disable changed ({label})")
                fan_old, fan_new = old.get("fan") or {}, new.get("fan") or {}
                if "fan" in norm and fan_new.get("mode") == "target" and (
                        fan_old.get("mode") != "target" or any(fan_old.get(k) != fan_new.get(k)
                                                               for k in ("target_c", "min_pct", "max_pct"))):
                    reasons.append(f"fan target mode is config-only ({label})")
                body = {"pci_id": pci}
                if mining_now and api_ok:
                    if "power_w" in norm:
                        pw = new["power_w"] if new["power_w"] is not None else self.power_default_for(pci)
                        if pw:
                            body["power_limit_w"] = int(pw)
                    if "core_offset" in norm:
                        body["core_offset_mhz"] = int(new["core_offset"])
                    if "mem_offset" in norm:
                        body["mem_offset_mhz"] = int(new["mem_offset"])
                    if "mem_lock_mhz" in norm:
                        body["mem_clock_mhz"] = int(new["mem_lock_mhz"])  # 0 unlocks
                    if "fan" in norm and fan_new.get("mode") in ("auto", "fixed"):
                        body["fan_pct"] = "auto" if fan_new["mode"] == "auto" else int(fan_new.get("pct", 70))
                elif any(k in norm for k in ("power_w", "core_offset", "mem_offset", "mem_lock_mhz", "fan")) and not mining_now \
                        and new.get("enabled") and old.get("enabled"):
                    reasons.append(f"{label} is not mining; OC changes apply at the next start")
                if len(body) > 1:
                    sent = {"power_limit_w": "power_w", "core_offset_mhz": "core_offset",
                            "mem_offset_mhz": "mem_offset", "mem_clock_mhz": "mem_lock_mhz", "fan_pct": "fan"}
                    try:
                        resp = self.api.oc(body)
                        # a backend may answer {"unsupported": [...]} for fields it can only set at start
                        later = set(resp.get("unsupported") or []) if isinstance(resp, dict) else set()
                        applied = [sent[k] for k in sent if k in body and k not in later]  # what really went live
                        if later:
                            reasons.append(f"{label}: " + ", ".join(sent[k].replace("_", " ") for k in sent if k in later)
                                           + f" apply at the next {self.NAME} restart")
                        self.event("info", source, f"{label}: applied live " + ", ".join(
                            f"{k}={new[k] if k != 'fan' else new['fan']['mode']}" for k in applied))
                    except Exception as e:
                        self.event("warn", source, f"{label}: saved, but live apply failed: {e}")
                        raise MinerError(f"settings saved, but live apply via {self.NAME} failed: {e}", 502)
            with self._lock:
                for r in reasons:
                    if r not in self._restart_reasons:
                        self._restart_reasons.append(r)
                restart_required = bool(self._restart_reasons) and running
                all_reasons = list(self._restart_reasons)
            if not applied and not reasons:
                self.event("info", source, f"{label}: settings saved" + ("" if running else " (miner stopped)"))
            if restart and restart_required:
                self.restart("settings change", source)
                restart_required, all_reasons = False, []
            return {"ok": True, "applied_live": applied, "restart_required": restart_required,
                    "restart_reasons": all_reasons, "settings": new}

    def reset_gpu(self, pci: str, source: str = "user") -> dict:
        return self.apply_gpu(pci, {"power_w": None, "core_offset": 0, "mem_offset": 0, "mem_lock_mhz": 0,
                                    "fan": {"mode": "auto"}},
                              source=source)

    def apply_profile(self, name: str, restart: bool = False, source: str = "user") -> dict:
        s = self.settings.get()
        prof = s["profiles"].get(name)
        if prof is None:
            raise MinerError(f"profile {name!r} not found", 404)
        results = {}
        with self._op_lock:
            for pci, fields in prof.items():
                pci_n = gpumod.normalize_pci(pci)
                if pci_n not in s["gpus"]:
                    results[pci_n] = {"ok": False, "error": "GPU not in settings"}
                    continue
                try:
                    results[pci_n] = self.apply_gpu(pci_n, fields, restart=False, source=source)
                except MinerError as e:
                    results[pci_n] = {"ok": False, "error": str(e)}
            with self._lock:
                running = self._pid is not None and self._state not in ("stopped", "stopping")
                required = bool(self._restart_reasons) and running
                reasons = list(self._restart_reasons)
            self.event("info", source, f"profile {name!r} applied")
            if restart and required:
                self.restart(f"profile {name}", source)
                required, reasons = False, []
        return {"ok": True, "profile": name, "results": results, "restart_required": required,
                "restart_reasons": reasons}

    # ---- gaming mode ----------------------------------------------------------------------------------------
    def gaming_doc(self) -> dict:
        s = self.settings.get()
        gm = s["gaming"]
        pci = gpumod.normalize_pci(gm["gpu"])
        return {"active": bool(gm["active"]), "gpu": pci, "label": (s["gpus"].get(pci) or {}).get("label") or pci,
                "afterburner_profile": int(gm["afterburner_profile"]),
                "afterburner_found": os.path.isfile(gm["afterburner_exe"])}

    def set_gaming(self, active: bool, source: str = "user") -> dict:
        """On: take the gaming GPU off mining (the other cards keep mining) and apply its Afterburner profile.
        Off: put it back on mining; bzminer's own power/offsets/fan replace the Afterburner OC at start."""
        self._guard_mutation("gaming mode")
        with self._op_lock:
            s = self.settings.get()
            gm = s["gaming"]
            pci = gpumod.normalize_pci(gm["gpu"])
            if pci not in s["gpus"]:
                raise MinerError(f"gaming GPU {pci} is not in settings", 404)
            label = s["gpus"][pci].get("label") or pci
            others = [p for p, g in s["gpus"].items() if p != pci and g.get("enabled")]
            running = self.running
            self.apply_gpu(pci, {"enabled": not active}, restart=False, source=source)

            def save(d):
                d["gaming"]["active"] = bool(active)
            self.settings.mutate(save)
            if active:
                if running and others:
                    self.restart("gaming mode on", source)  # the stop resets this card to stock; the start skips it
                elif running:
                    self.stop(source=source)  # it was the only mining card
                still = ", ".join(s["gpus"][p].get("label") or p for p in others)
                self.event("info", source, f"gaming mode ON: {label} off mining"
                           + (f", {still} still mining" if others and running else "")
                           + f"; applying Afterburner profile {gm['afterburner_profile']}")
                self._apply_afterburner(gm["apply_delay_s"] if running and others else 0)
            else:
                if running:
                    # The miner doesn't own this card while gaming, so the restart's stop won't reset it, and
                    # Afterburner's gaming OC would stay under bzminer's offsets (the 5070 then mines ~10% slower,
                    # clock up, hashrate down). Reset it to stock through the running miner's API first.
                    with self._lock:
                        pdef = next((g.get("power_default_w") or (self._ranges.get(pci) or {}).get("power_default")
                                     for g in self._gpus if g.get("pci") == pci), None)
                    try:
                        if self._oc_reset_via_api([(pci, pdef)]):
                            self.sleep(OC_RESET_SETTLE_S)
                    except Exception:
                        self.log.exception("resetting %s after gaming failed", pci)
                    self.restart("gaming mode off", source)
                else:
                    self.start(source=source)
                self.event("info", source, f"gaming mode OFF: {label} back to mining")
            return {"ok": True, "gaming": self.gaming_doc()}

    def _apply_afterburner(self, delay: float):
        """Apply Afterburner profile N (`MSIAfterburner.exe -ProfileN`) after `delay` s (lets the restarted miner
        settle), then re-assert the mining cards' OC in case Afterburner touched them too."""
        gm = self.settings.get()["gaming"]
        exe, prof = gm["afterburner_exe"], int(gm["afterburner_profile"])

        def run():
            if delay:
                self.sleep(delay)
            if not self.settings.get()["gaming"]["active"]:
                return  # switched off meanwhile
            if not os.path.isfile(exe):
                self.event("warn", "gaming", f"MSI Afterburner not found at {exe}: apply profile {prof} yourself")
                return
            try:
                self.popen([exe, f"-Profile{prof}"], cwd=os.path.dirname(exe), stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS)
            except Exception as e:
                hint = " (Afterburner needs admin: run Mining Control elevated)" \
                    if getattr(e, "winerror", None) == 740 else ""
                self.event("error", "gaming", f"could not run Afterburner -Profile{prof}: {e}{hint}")
                return
            self.event("info", "gaming", f"Afterburner profile {prof} applied")
            self.sleep(AFTERBURNER_SETTLE_S)
            self._reassert_mining_oc()

        if delay:
            self._ab_thread = threading.Thread(target=run, name="afterburner", daemon=True)
            self._ab_thread.start()
        else:
            run()

    def _reassert_mining_oc(self):
        """Push the saved power/offsets/fan of every card the miner owns back through the API (live, no restart)."""
        with self._lock:
            owned = set(self._mining_pcis or ())
            api_ok = self._api_ok
        if not owned or not api_ok:
            return
        s = self.settings.get()
        for pci in sorted(owned):
            g = s["gpus"].get(pci)
            if not g or not g.get("enabled"):
                continue
            body = {"pci_id": pci, "core_offset_mhz": int(g.get("core_offset") or 0),
                    "mem_offset_mhz": int(g.get("mem_offset") or 0)}
            pw = g.get("power_w") if g.get("power_w") is not None else self.power_default_for(pci)
            if pw:
                body["power_limit_w"] = int(pw)
            fan = g.get("fan") or {}
            if fan.get("mode") in ("auto", "fixed"):
                body["fan_pct"] = "auto" if fan["mode"] == "auto" else int(fan.get("pct", 70))
            try:
                self.api.oc(body)
            except Exception as e:
                self.log.warning("re-assert OC %s failed: %s", pci, e)

    def step_down_core_offset(self, pci: str, step: int, min_offset: int):
        """Guardian step-down. Returns (old, new) or None if nothing changed."""
        self._guard_mutation("step-down")
        s = self.settings.get()
        g = s["gpus"].get(pci)
        if not g:
            return None
        old = int(g.get("core_offset") or 0)
        new = max(int(min_offset), old - int(step))
        if new >= old:
            return None

        def save(d):
            d["gpus"][pci]["core_offset"] = new
        self.settings.mutate(save)
        return old, new
