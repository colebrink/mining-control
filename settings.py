"""settings.py - load / validate / save settings.json (atomic writes).

CONTROL_HOME (env var) relocates settings.json, data/ and logs/. Default C:\\Mining\\control.
"""
from __future__ import annotations

import copy
import ipaddress
import json
import math
import os
import threading

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_HOME = r"C:\Mining\control"

DEFAULTS = {
    "wallet": "YOUR_PRL_WALLET",
    "worker": "my-rig",
    "pool": {"url": "stratum+tcp://prl-us.kryptex.network:7048", "pass": "x", "algo": "pearl"},
    "bzminer_dir": "C:\\Mining\\bzminer\\bzminer_v100.16_windows",
    "bzminer_http_port": 4014,
    # which miner runs the cards: "bzminer" or "srbminer" (srbminer.py; switching needs a Mining Control restart)
    "miner": "bzminer",
    "srbminer_dir": "C:\\Mining\\srbminer\\SRBMiner-Multi-3-8-0",
    "srbminer_api_port": 21550,
    "show_miner_console": False,
    "safety": {"max_temp_c": 85, "sustain_s": 15},
    "autostart_mining": True,
    "autostart_delay_s": 30,
    "gpus": {
        "0000:01:00": {"label": "RTX 5070", "enabled": True, "power_w": 200, "core_offset": 350, "mem_offset": 0,
                       "fan": {"mode": "fixed", "pct": 75, "target_c": 70, "min_pct": 60, "max_pct": 100}},
        "0000:10:00": {"label": "RTX 3060", "enabled": True, "power_w": 100, "core_offset": 225, "mem_offset": 0,
                       "fan": {"mode": "fixed", "pct": 70, "target_c": 70, "min_pct": 40, "max_pct": 100}},
    },
    "profiles": {
        "Quiet": {"0000:01:00": {"power_w": 175, "core_offset": 350, "fan": {"mode": "auto"}},
                  "0000:10:00": {"power_w": 100, "core_offset": 225, "fan": {"mode": "auto"}}},
        "Balanced": {"0000:01:00": {"power_w": 200, "core_offset": 350, "fan": {"mode": "fixed", "pct": 75}},
                     "0000:10:00": {"power_w": 100, "core_offset": 225, "fan": {"mode": "fixed", "pct": 70}}},
        "Max": {"0000:01:00": {"power_w": 250, "core_offset": 350, "fan": {"mode": "fixed", "pct": 85}},
                "0000:10:00": {"power_w": 130, "core_offset": 225, "fan": {"mode": "fixed", "pct": 70}}},
    },
    "guardian": {"enabled": True, "check_interval_s": 10, "stall_seconds": 120, "stall_power_fraction": 0.5,
                 "api_timeout_restart_s": 60, "pool_disconnect_restart_s": 600,
                 "max_restarts_per_hour": 4, "step_down_mhz": 25, "min_core_offset": 0,
                 "heal_enabled": True, "heal_drop_pct": 7, "heal_minutes": 10},
    "history": {"sample_interval_s": 10, "retention_days": 30},
    "external": {"refresh_min": 10, "usd_cad_fallback": 1.41, "dev_fee": 0.01},
    # Gaming mode: one switch takes `gpu` off mining (the other cards keep going) and applies MSI Afterburner
    # profile N to it; switching back re-enables it and bzminer's own OC takes over again.
    "gaming": {"active": False, "gpu": "0000:01:00",
               "afterburner_exe": "C:\\Program Files (x86)\\MSI Afterburner\\MSIAfterburner.exe",
               "afterburner_profile": 1, "apply_delay_s": 12},
    # AI mode (ai.py): pause mining and load the local LLM onto the GPUs; back to mining after idle_min unused.
    "ai": {"active": False, "resume_mining": False, "clocks_pending": False, "model": "qwen3:32b", "idle_min": 30,
           "context": 65536, "ollama_url": "http://127.0.0.1:11434",
           "ollama_exe": os.path.join(os.path.expanduser("~"), "AppData", "Local", "Programs", "Ollama", "ollama.exe"),
           "webui_bat": os.path.join(os.path.expanduser("~"), "open-webui", "start.bat"), "webui_port": 3000, "phone_port": 3080,
           "comfy_bat": os.path.join(os.path.expanduser("~"), "ComfyUI", "start_comfy.bat"), "image_port": 7861},
    # Screen boost (screenboost.py): lock this card's memory at mem_lock_mhz while its screen is off (SRBMiner only).
    "screen_boost": {"enabled": True, "gpu": "0000:01:00", "mem_lock_mhz": 810, "off_delay_s": 20},
    # Alerts (alerts.py): text me (via the Personal Assistant's Telnyx number) when mining silently stops, a card
    # stops hashing, the pool sees much less than the rig, or a card is stuck slow. Never more than max_texts_per_day.
    "alerts": {"enabled": True, "texts": True, "down_min": 15, "pool_ratio": 0.85, "slow_pct": 7,
               "max_texts_per_day": 6},
    # Phone access (SPEC-PHONE.md). The PIN itself is never stored: only PBKDF2 hash + salt.
    "remote": {"enabled": False, "port": 4101, "bind": "", "pin_hash": "", "pin_salt": "",
               "session_hours": 720, "widget_token": ""},
}

# Entry created for a GPU that appears but is not in settings (new card).
GPU_DEFAULT = {"label": "", "enabled": True, "power_w": None, "core_offset": 0, "mem_offset": 0, "mem_lock_mhz": 0,
               "fan": {"mode": "auto", "pct": 70, "target_c": 70, "min_pct": 40, "max_pct": 100}}

BUILTIN_PROFILES = ("Quiet", "Balanced", "Max")
FAN_MODES = ("auto", "fixed", "target")


class SettingsError(ValueError):
    pass


def control_home() -> str:
    return os.environ.get("CONTROL_HOME") or DEFAULT_HOME


class Paths:
    """All file locations derived from CONTROL_HOME."""

    def __init__(self, home: str | None = None):
        self.home = os.path.abspath(home or control_home())
        self.settings = os.path.join(self.home, "settings.json")
        self.data_dir = os.path.join(self.home, "data")
        self.logs_dir = os.path.join(self.home, "logs")
        self.bz_config = os.path.join(self.home, "bzminer.config.json")
        self.history_db = os.path.join(self.data_dir, "history.sqlite")
        self.external_cache = os.path.join(self.data_dir, "external-cache.json")
        self.fork_cache = os.path.join(self.data_dir, "fork-cache.json")
        self.difficulty_cache = os.path.join(self.data_dir, "difficulty-cache.json")
        self.price_cache = os.path.join(self.data_dir, "price-cache.json")
        self.ranges = os.path.join(self.data_dir, "ranges.json")
        self.sessions = os.path.join(self.data_dir, "sessions.json")
        self.control_log = os.path.join(self.logs_dir, "control.log")
        self.bzminer_log = os.path.join(self.logs_dir, "bzminer.log")
        self.bzminer_prev_log = os.path.join(self.logs_dir, "bzminer.prev.log")
        self.static_dir = os.path.join(APP_DIR, "static")

    def ensure(self):
        for d in (self.home, self.data_dir, self.logs_dir):
            os.makedirs(d, exist_ok=True)


def deep_merge(base, override):
    """Return a new dict: base updated recursively by override (dicts merge, everything else replaces)."""
    out = copy.deepcopy(base)
    if not isinstance(override, dict):
        return copy.deepcopy(override)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def atomic_write_json(path: str, data) -> None:
    """Write JSON to a temp file in the same directory, fsync, then os.replace (atomic on NTFS)."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _num(v, name, lo=None, hi=None, allow_none=False, integer=False):
    if v is None:
        if allow_none:
            return None
        raise SettingsError(f"{name} must be a number")
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise SettingsError(f"{name} must be a finite number")
    if lo is not None and v < lo:
        raise SettingsError(f"{name} must be >= {lo}")
    if hi is not None and v > hi:
        raise SettingsError(f"{name} must be <= {hi}")
    return int(round(v)) if integer else v


def normalize_gpu_entry(entry: dict, name_hint: str = "") -> dict:
    """Fill a settings.gpus[pci] object with defaults and validate basic types (ranges are checked by the manager)."""
    e = deep_merge(GPU_DEFAULT, entry or {})
    if not e.get("label"):
        e["label"] = name_hint or ""
    e["label"] = str(e["label"])[:40]
    e["enabled"] = bool(e.get("enabled", True))
    e["power_w"] = _num(e.get("power_w"), "power_w", 1, 2000, allow_none=True, integer=True)
    e["core_offset"] = _num(e.get("core_offset", 0), "core_offset", -3000, 3000, integer=True)
    e["mem_offset"] = _num(e.get("mem_offset", 0), "mem_offset", -5000, 10000, integer=True)
    e["mem_lock_mhz"] = _num(e.get("mem_lock_mhz", 0) or 0, "mem_lock_mhz", 0, 20000, integer=True)  # 0 = unlocked
    fan = e.get("fan") or {}
    if not isinstance(fan, dict):
        raise SettingsError("fan must be an object")
    mode = str(fan.get("mode", "auto")).lower()
    if mode not in FAN_MODES:
        raise SettingsError(f"fan.mode must be one of {FAN_MODES}")
    fan["mode"] = mode
    fan["pct"] = _num(fan.get("pct", 70), "fan.pct", 0, 100, integer=True)
    fan["target_c"] = _num(fan.get("target_c", 70), "fan.target_c", 30, 95, integer=True)
    fan["min_pct"] = _num(fan.get("min_pct", 40), "fan.min_pct", 0, 100, integer=True)
    fan["max_pct"] = _num(fan.get("max_pct", 100), "fan.max_pct", 0, 100, integer=True)
    if fan["min_pct"] > fan["max_pct"]:
        raise SettingsError("fan.min_pct must be <= fan.max_pct")
    e["fan"] = fan
    return e


def validate(data: dict) -> dict:
    """Validate + normalise a full settings document. Returns a new dict; raises SettingsError."""
    if not isinstance(data, dict) and data is not None:
        raise SettingsError("settings must be an object")
    d = deep_merge(DEFAULTS, data or {})
    for key in ("pool", "safety", "guardian", "history", "external", "remote", "gaming", "screen_boost", "ai", "alerts"):
        if not isinstance(d.get(key), dict):
            raise SettingsError(f"{key} must be an object")
    for key in ("wallet", "worker"):
        if not isinstance(d.get(key), str) or not d[key].strip():
            raise SettingsError(f"{key} must be a non-empty string")
        d[key] = d[key].strip()
    pool = d.get("pool")
    if not isinstance(pool, dict) or not str(pool.get("url", "")).strip():
        raise SettingsError("pool.url must be set")
    pool["url"] = str(pool["url"]).strip()
    pool["pass"] = str(pool.get("pass", "x"))
    pool["algo"] = str(pool.get("algo", "pearl")).strip() or "pearl"
    d["bzminer_dir"] = str(d.get("bzminer_dir") or DEFAULTS["bzminer_dir"])
    d["bzminer_http_port"] = _num(d.get("bzminer_http_port"), "bzminer_http_port", 1, 65535, integer=True)
    d["show_miner_console"] = bool(d.get("show_miner_console"))
    d["miner"] = str(d.get("miner") or "bzminer").strip().lower()
    if d["miner"] not in ("bzminer", "srbminer"):
        raise SettingsError("miner must be bzminer or srbminer")
    d["srbminer_dir"] = str(d.get("srbminer_dir") or DEFAULTS["srbminer_dir"])
    d["srbminer_api_port"] = _num(d.get("srbminer_api_port"), "srbminer_api_port", 1, 65535, integer=True)
    d["autostart_mining"] = bool(d.get("autostart_mining"))
    d["autostart_delay_s"] = _num(d.get("autostart_delay_s"), "autostart_delay_s", 0, 3600, integer=True)
    s = d["safety"]
    s["max_temp_c"] = _num(s.get("max_temp_c"), "safety.max_temp_c", 0, 120, integer=True)
    s["sustain_s"] = _num(s.get("sustain_s"), "safety.sustain_s", 0, 3600, integer=True)
    gpus = d.get("gpus")
    if not isinstance(gpus, dict):
        raise SettingsError("gpus must be an object")
    d["gpus"] = {str(pci): normalize_gpu_entry(v, str(pci)) for pci, v in gpus.items()}
    profs = d.get("profiles")
    if not isinstance(profs, dict):
        raise SettingsError("profiles must be an object")
    for name, prof in profs.items():
        if not isinstance(prof, dict):
            raise SettingsError(f"profile {name!r} must be an object of pci -> fields")
    g = d["guardian"]
    g["enabled"] = bool(g.get("enabled", True))
    g["check_interval_s"] = _num(g.get("check_interval_s"), "guardian.check_interval_s", 2, 600, integer=True)
    g["stall_seconds"] = _num(g.get("stall_seconds"), "guardian.stall_seconds", 10, 3600, integer=True)
    g["stall_power_fraction"] = _num(g.get("stall_power_fraction"), "guardian.stall_power_fraction", 0.0, 1.0)
    g["api_timeout_restart_s"] = _num(g.get("api_timeout_restart_s"), "guardian.api_timeout_restart_s", 10, 3600, integer=True)
    g["pool_disconnect_restart_s"] = _num(g.get("pool_disconnect_restart_s"), "guardian.pool_disconnect_restart_s", 30, 86400, integer=True)
    g["max_restarts_per_hour"] = _num(g.get("max_restarts_per_hour"), "guardian.max_restarts_per_hour", 0, 100, integer=True)
    g["step_down_mhz"] = _num(g.get("step_down_mhz"), "guardian.step_down_mhz", 0, 500, integer=True)
    g["min_core_offset"] = _num(g.get("min_core_offset"), "guardian.min_core_offset", -1000, 1000, integer=True)
    g["heal_enabled"] = bool(g.get("heal_enabled", True))
    g["heal_drop_pct"] = _num(g.get("heal_drop_pct", 7), "guardian.heal_drop_pct", 3, 50)
    g["heal_minutes"] = _num(g.get("heal_minutes", 10), "guardian.heal_minutes", 3, 120, integer=True)
    h = d["history"]
    h["sample_interval_s"] = _num(h.get("sample_interval_s"), "history.sample_interval_s", 2, 600, integer=True)
    h["retention_days"] = _num(h.get("retention_days"), "history.retention_days", 1, 3650, integer=True)
    x = d["external"]
    x["refresh_min"] = _num(x.get("refresh_min"), "external.refresh_min", 1, 1440, integer=True)
    x["usd_cad_fallback"] = _num(x.get("usd_cad_fallback"), "external.usd_cad_fallback", 0.1, 10)
    x["dev_fee"] = _num(x.get("dev_fee"), "external.dev_fee", 0, 0.5)
    gm = d["gaming"]
    gm["active"] = bool(gm.get("active"))
    gm["gpu"] = str(gm.get("gpu") or DEFAULTS["gaming"]["gpu"]).strip()
    gm["afterburner_exe"] = str(gm.get("afterburner_exe") or DEFAULTS["gaming"]["afterburner_exe"])
    gm["afterburner_profile"] = _num(gm.get("afterburner_profile"), "gaming.afterburner_profile", 1, 5, integer=True)
    gm["apply_delay_s"] = _num(gm.get("apply_delay_s"), "gaming.apply_delay_s", 0, 120, integer=True)
    ai = d["ai"]
    ai["active"] = bool(ai.get("active"))
    ai["resume_mining"] = bool(ai.get("resume_mining"))
    ai["clocks_pending"] = bool(ai.get("clocks_pending"))
    for k in ("model", "ollama_url", "ollama_exe", "webui_bat"):
        ai[k] = str(ai.get(k) or DEFAULTS["ai"][k]).strip()
    ai["comfy_bat"] = str(ai["comfy_bat"] if ai.get("comfy_bat") is not None else DEFAULTS["ai"]["comfy_bat"]).strip()
    ai["image_port"] = _num(ai.get("image_port", 7861), "ai.image_port", 1, 65535, integer=True)
    ai["idle_min"] = _num(ai.get("idle_min"), "ai.idle_min", 5, 1440, integer=True)
    ai["context"] = _num(ai.get("context"), "ai.context", 2048, 262144, integer=True)
    ai["webui_port"] = _num(ai.get("webui_port"), "ai.webui_port", 1, 65535, integer=True)
    ai["phone_port"] = _num(ai.get("phone_port"), "ai.phone_port", 1, 65535, integer=True)
    sb = d["screen_boost"]
    sb["enabled"] = bool(sb.get("enabled"))
    sb["gpu"] = str(sb.get("gpu") or DEFAULTS["screen_boost"]["gpu"]).strip()
    sb["mem_lock_mhz"] = _num(sb.get("mem_lock_mhz"), "screen_boost.mem_lock_mhz", 405, 14001, integer=True)
    sb["off_delay_s"] = _num(sb.get("off_delay_s"), "screen_boost.off_delay_s", 0, 3600, integer=True)
    al = d["alerts"]
    al["enabled"] = bool(al.get("enabled"))
    al["texts"] = bool(al.get("texts"))
    al["down_min"] = _num(al.get("down_min"), "alerts.down_min", 3, 1440, integer=True)
    al["pool_ratio"] = _num(al.get("pool_ratio"), "alerts.pool_ratio", 0.5, 0.99)
    al["slow_pct"] = _num(al.get("slow_pct"), "alerts.slow_pct", 2, 50)
    al["max_texts_per_day"] = _num(al.get("max_texts_per_day"), "alerts.max_texts_per_day", 0, 50, integer=True)
    r = d["remote"]
    r["enabled"] = bool(r.get("enabled"))
    r["port"] = _num(r.get("port"), "remote.port", 1, 65535, integer=True)
    r["bind"] = str(r.get("bind") or "").strip()
    if r["bind"]:  # the listener binds it and it is spliced into URLs/netsh output: an IPv4 literal only
        try:
            ipaddress.IPv4Address(r["bind"])
        except ValueError:
            raise SettingsError("remote.bind must be an IPv4 address (or empty for the LAN IP)")
    r["pin_hash"] = str(r.get("pin_hash") or "")
    r["pin_salt"] = str(r.get("pin_salt") or "")
    r["session_hours"] = _num(r.get("session_hours"), "remote.session_hours", 1, 24 * 365, integer=True)
    r["widget_token"] = str(r.get("widget_token") or "")
    return d


class Settings:
    """Thread-safe settings holder. `get()` returns a deep copy; `mutate(fn)` edits + saves atomically."""

    def __init__(self, path: str, log=None):
        self.path = path
        self._lock = threading.RLock()
        self._log = log
        self._data = None

    def load(self) -> dict:
        with self._lock:
            raw = {}
            if os.path.exists(self.path):
                try:
                    with open(self.path, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                except Exception as e:  # corrupt file: keep a copy, fall back to defaults
                    if self._log:
                        self._log.error("settings.json unreadable (%s); using defaults, keeping copy as settings.json.bad", e)
                    try:
                        os.replace(self.path, self.path + ".bad")
                    except OSError:
                        pass
                    raw = {}
            try:
                self._data = validate(raw)
            except SettingsError as e:
                if self._log:
                    self._log.error("settings.json invalid (%s); using defaults", e)
                self._data = validate({})
            if not os.path.exists(self.path) or self._data != raw:
                self.save()
            return self.get()

    def save(self) -> None:
        with self._lock:
            atomic_write_json(self.path, self._data)

    def get(self) -> dict:
        with self._lock:
            if self._data is None:
                self.load()
            return copy.deepcopy(self._data)

    def mutate(self, fn):
        """fn(data) edits the dict in place (or returns a new one). Validated, then saved atomically."""
        with self._lock:
            work = self.get()
            res = fn(work)
            if isinstance(res, dict):
                work = res
            self._data = validate(work)
            self.save()
            return copy.deepcopy(self._data)

    def replace(self, data: dict):
        return self.mutate(lambda _: data)
