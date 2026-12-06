"""ai.py - AI mode: pause mining, bring up the local LLM (Ollama + Open WebUI) on both GPUs, and go back to mining
once the model has sat idle.

The model (a local 27B model, 18 GB) only runs fully on the GPUs (~30 tok/s vs ~3 spilled to the
CPU) when the miner isn't holding VRAM, so the two can't share the cards. ON: stop the miner (remembering whether it
was mining), start Ollama and Open WebUI if they're down, preload the model with keep_alive = idle_min. Ollama
unloads it idle_min after the last chat (Open WebUI sends the same keep_alive); the watcher sees it gone and switches
back on its own. OFF: unload the model, restart the miner if it was mining before.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.request

CHECK_S = 15
MISSES_TO_RESUME = 2      # model absent this many checks in a row (after loading) -> idle -> back to mining
# The AI runs at STOCK clocks. Afterburner's gaming profile (+250 core / +2200 mem on the 5070) stayed applied after
# gaming mode and the model then hit "CUDA illegal memory access" crashes and garbage/repeating output (2026-11-05).
# Afterburner Profile 2 on the 5070 is stock (power 100%, core +0, mem +0); the miner re-applies its own OC at start.
STOCK_PROFILE = 2
# ...and once Afterburner has set the offsets, the driver ignores the miner's own --gpu-coffset until a reboot: after
# every AI session (2026-11-08..21) both cards mined at stock core clocks at the same power (5070 ~2730 vs ~2900 MHz,
# -6%; 3060 ~1710 vs ~1870 MHz, -9%; ~13 TH/s total) and restarting the miner never fixed it. Applying the mining
# core offsets THROUGH Afterburner does (tested 2026-11-21 21:04: 178 -> 192.5 TH/s live, no miner restart, clocks
# identical to a fresh boot, no doubling). Profile 4 = core offsets only; power, memory and fans stay the miner's.
MINING_PROFILE = 4
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200


def _uptime_s() -> float:
    """Seconds since Windows booted (GetTickCount64); a huge number if it can't be read."""
    try:
        import ctypes
        f = ctypes.windll.kernel32.GetTickCount64
        f.restype = ctypes.c_ulonglong
        return f() / 1000.0
    except Exception:
        return 1e9


def http_json(url: str, body: dict | None = None, timeout: float = 5.0):
    """GET (body None) or POST JSON; returns the parsed reply. Raises on network/HTTP errors."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw) if raw else {}


class AIMode:
    def __init__(self, manager, settings, log, event, http=http_json, popen=subprocess.Popen, clock=time.time,
                 sleep=time.sleep, run=subprocess.run):
        self.manager, self.settings, self.log, self.event = manager, settings, log, event
        self.http, self.popen, self.clock, self.sleep, self.run = http, popen, clock, sleep, run
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self.phase = "off"        # off | starting | loading | ready | stopping | error
        self.message = ""
        self._misses = 0
        a = self.settings.get()["ai"]
        if a["active"]:
            self.phase = "ready"  # server restarted mid-session: the watcher resumes mining once the model is gone

    # ---- probes (never raise)
    def _cfg(self) -> dict:
        return self.settings.get()["ai"]

    def ollama_up(self) -> bool:
        try:
            self.http(self._cfg()["ollama_url"] + "/api/version", timeout=2)
            return True
        except Exception:
            return False

    def webui_up(self) -> bool:
        try:
            self.http(f"http://127.0.0.1:{self._cfg()['webui_port']}/health", timeout=2)
            return True
        except Exception:
            return False

    def images_up(self) -> bool:
        try:
            self.http(f"http://127.0.0.1:{self._cfg()['image_port']}/health", timeout=2)
            return True
        except Exception:
            return False

    def images_recent(self, a) -> bool:
        """True while an image is being made or one finished less than idle_min ago (the shim's /status)."""
        try:
            st = self.http(f"http://127.0.0.1:{a['image_port']}/status", timeout=2)
        except Exception:
            return False
        return bool(st.get("busy")) or (float(st.get("now") or 0) - float(st.get("last_job_end") or 0)
                                          < a["idle_min"] * 60)

    def loaded(self):
        """(loaded, expires_at_iso or None) for the configured model."""
        a = self._cfg()
        try:
            ps = self.http(a["ollama_url"] + "/api/ps", timeout=10)
        except Exception:
            # Ollama too busy to answer (e.g. reading a 40k-token chat) is NOT "model gone": None = unknown, so the
            # watcher doesn't count it as idle (it switched AI mode off mid-answer twice on 2026-11-04)
            return None, None
        for m in ps.get("models") or []:
            if m.get("name") == a["model"] or m.get("model") == a["model"]:
                return True, m.get("expires_at")
        return False, None

    def doc(self) -> dict:
        a = self._cfg()
        loaded, expires = self.loaded() if a["active"] else (False, None)
        return {"active": bool(a["active"]), "phase": self.phase, "message": self.message, "model": a["model"],
                "loaded": loaded, "expires_at": expires, "idle_min": a["idle_min"],
                "resume_mining": bool(a["resume_mining"]), "webui_port": a["webui_port"],
                "phone_port": a["phone_port"]}

    # ---- switch
    def set_active(self, active: bool, source: str = "user") -> dict:
        if getattr(self.manager, "observe_only", False):
            raise RuntimeError("refused: server is in observe (read-only) mode")
        with self._lock:
            a = self._cfg()
            if active == bool(a["active"]) and self.phase not in ("error",):
                return {"ok": True, "ai": self.doc()}
            if active:
                resume = self.manager.desired == "mining" or self.manager.running
                self._save(active=True, resume_mining=resume)
                self.phase, self.message, self._misses = "starting", "stopping the miner", 0
                self.event("info", source, "AI mode ON: mining paused, loading the model on the GPUs")
                threading.Thread(target=self._bring_up, args=(source,), name="ai-up", daemon=True).start()
            else:
                self._wind_down(source, reason="AI mode OFF")
        return {"ok": True, "ai": self.doc()}

    def _save(self, **kw):
        def mut(d):
            d["ai"].update(kw)
        self.settings.mutate(mut)

    def stock_clocks(self, source: str = "ai") -> bool:
        """Put the GPUs at stock clocks for the AI: Afterburner's stock profile (clears its offsets - nvidia-smi
        can't), then nvidia-smi -rgc / -rmc (clock locks). Verifies the memory clocks are back at or under the
        cards' stock maximum. Never raises; True when verified."""
        exe = (self.settings.get().get("gaming") or {}).get("afterburner_exe") or ""
        try:
            if exe and os.path.isfile(exe):
                self._ensure_stock_profiles(os.path.join(os.path.dirname(exe), "Profiles"))
                self.popen([exe, f"-Profile{STOCK_PROFILE}"], cwd=os.path.dirname(exe), stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
                self._save(clocks_pending=True)   # the next time the miner runs, restore its clocks (MINING_PROFILE)
                self.sleep(4)          # Afterburner applies within ~1-2 s
            for flag in ("-rgc", "-rmc"):
                self.run(["nvidia-smi", flag], capture_output=True, timeout=15, creationflags=CREATE_NO_WINDOW)
            out = self.run(["nvidia-smi", "--query-gpu=name,clocks.mem,clocks.max.mem", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=15, creationflags=CREATE_NO_WINDOW).stdout or ""
            high = []
            for line in out.strip().splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit() and int(parts[1]) > int(parts[2]) + 50:
                    high.append(f"{parts[0].replace('NVIDIA GeForce ', '')} memory {parts[1]} > stock {parts[2]} MHz")
            if high:
                self.event("warn", source, "AI mode: GPU still overclocked (" + "; ".join(high) + ") - reset it in Afterburner")
                return False
            self.event("info", source, f"AI mode: GPUs at stock clocks (Afterburner profile {STOCK_PROFILE})")
            return True
        except Exception as e:
            self.log.warning("stock clocks for AI mode failed: %s", e)
            self.event("warn", source, f"AI mode: couldn't reset the GPU clocks to stock ({e})")
            return False

    def _ensure_stock_profiles(self, folder: str):
        """Every NVIDIA card needs a stock Profile N in Afterburner, or -ProfileN leaves that card's offsets alone.
        The miner sets offsets at launch and they STAY after it stops (srbminer.py: nvidia-smi can't undo them):
        the 3060 kept +225 core (boosting to 2175 > its 2100 MHz stock max) under the AI, 2026-11-05.
        Adds the section where it's missing (power 100%, core +0, mem +0; fans untouched). Needs admin (we are)."""
        try:
            names = [n for n in os.listdir(folder) if n.upper().startswith("VEN_10DE") and n.lower().endswith(".cfg")]
        except OSError:
            return
        for n in names:
            p = os.path.join(folder, n)
            try:
                with open(p, encoding="utf-8", errors="replace") as f:
                    text = f.read()
                if f"[Profile{STOCK_PROFILE}]" in text:
                    continue
                with open(p, "a", encoding="utf-8") as f:
                    f.write(("" if text.endswith("\n") else "\n")
                            + f"[Profile{STOCK_PROFILE}]\nFormat=2\nPowerLimit=100\nCoreClkBoost=0\nMemClkBoost=0\n")
                self.log.info("added a stock Afterburner Profile%s to %s", STOCK_PROFILE, n)
            except OSError as e:
                self.log.warning("couldn't add a stock Afterburner profile to %s: %s", n, e)

    def mining_clocks(self, source: str = "ai") -> bool:
        """Mining resumed after the AI: put the mining cards' core offsets back through Afterburner (see
        MINING_PROFILE). Rewrites Profile 4 from the current settings each time, so offset changes carry over; cards
        that aren't mining get no Profile 4 section (Afterburner then leaves them alone). Never raises."""
        s = self.settings.get()
        exe = (s.get("gaming") or {}).get("afterburner_exe") or ""
        if not exe or not os.path.isfile(exe):
            return False
        try:
            folder = os.path.join(os.path.dirname(exe), "Profiles")
            offsets = {}
            for pci, g in (s.get("gpus") or {}).items():
                if g.get("enabled"):
                    try:
                        offsets[int(pci.split(":")[1], 16)] = int(g.get("core_offset") or 0)   # "0000:10:00" -> bus 16
                    except (IndexError, ValueError):
                        continue
            wrote = 0
            for n in os.listdir(folder):
                m = re.search(r"&BUS_(\d+)&", n)
                if not (n.upper().startswith("VEN_10DE") and n.lower().endswith(".cfg") and m):
                    continue
                p = os.path.join(folder, n)
                with open(p, encoding="utf-8", errors="replace") as f:
                    text = f.read()
                text = re.sub(rf"(?ms)^\[Profile{MINING_PROFILE}\]\r?\n.*?(?=^\[|\Z)", "", text)
                bus = int(m.group(1))
                if bus in offsets:
                    text += ("" if text.endswith("\n") else "\n") \
                        + f"[Profile{MINING_PROFILE}]\nFormat=2\nCoreClkBoost={offsets[bus] * 1000}\n"
                    wrote += 1
                with open(p, "w", encoding="utf-8") as f:
                    f.write(text)
            if not wrote:
                return False
            self.popen([exe, f"-Profile{MINING_PROFILE}"], cwd=os.path.dirname(exe), stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
            self._save(clocks_pending=False)
            self.event("info", source, f"mining clocks restored after AI mode (Afterburner profile {MINING_PROFILE})")
            return True
        except Exception as e:
            self.log.warning("restoring mining clocks after AI mode failed: %s", e)
            self.event("warn", source, f"couldn't restore the mining clocks after AI mode ({e}); a reboot fixes it")
            self._save(clocks_pending=False)     # one warning, not one every watcher tick
            return False

    def _bring_up(self, source: str):
        a = self._cfg()
        try:
            if self.manager.running or self.manager.desired == "mining":
                self.manager.stop(source=source)
            self.message = "putting the GPUs at stock clocks"
            self.stock_clocks(source)
            if not self.ollama_up():
                self.message = "starting Ollama"
                env = dict(os.environ, OLLAMA_CONTEXT_LENGTH=str(a["context"]), OLLAMA_FLASH_ATTENTION="1",
                           OLLAMA_KV_CACHE_TYPE="q8_0", OLLAMA_KEEP_ALIVE=f"{a['idle_min']}m")
                self.popen([a["ollama_exe"], "serve"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL,
                           creationflags=CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)
                for _ in range(30):
                    if self.ollama_up():
                        break
                    self.sleep(1)
                else:
                    raise RuntimeError("Ollama didn't start within 30 s")
            if not self.webui_up() and os.path.isfile(a["webui_bat"]):
                self.message = "starting Open WebUI"
                self.popen(["cmd.exe", "/c", a["webui_bat"]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP)
            if a["comfy_bat"] and os.path.isfile(a["comfy_bat"]) and not self.images_up():
                # image generation (ComfyUI on the 3060 + the A1111 shim Open WebUI calls); it frees its VRAM itself
                self.popen(["cmd.exe", "/c", a["comfy_bat"]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP)
            if not self._cfg()["active"]:
                return  # switched off meanwhile
            self.phase, self.message = "loading", "loading the model onto the GPUs (~10-40 s)"
            self.http(a["ollama_url"] + "/api/generate",
                      {"model": a["model"], "prompt": "", "keep_alive": f"{a['idle_min']}m",
                       "options": {"num_gpu": 999, "num_ctx": a["context"]}}, timeout=300)
            if not self._cfg()["active"]:
                return
            self.phase, self.message, self._misses = "ready", "", 0
            self.event("info", "ai", f"AI ready: {a['model']} loaded on the GPUs")
        except Exception as e:
            self.log.exception("AI mode bring-up failed")
            self.phase, self.message = "error", str(e)
            self.event("error", "ai", f"AI mode failed: {e}")

    def _wind_down(self, source: str, reason: str):
        a = self._cfg()
        self.phase, self.message = "stopping", "unloading the model"
        try:
            self.http(a["ollama_url"] + "/api/generate", {"model": a["model"], "keep_alive": 0}, timeout=30)
        except Exception as e:
            self.log.warning("unloading the model failed: %s", e)
        resume = bool(a["resume_mining"])
        self._save(active=False, resume_mining=False)
        self.phase, self.message, self._misses = "off", "", 0
        if resume and not self.manager.running:
            try:
                self.manager.start(source=source)
            except Exception as e:
                self.event("error", "ai", f"{reason}, but restarting the miner failed: {e}")
                return
        if self.manager.running:
            self.mining_clocks(source)
        self.event("info", source, f"{reason}" + (": back to mining" if resume else ""))

    # ---- watcher
    def tick(self):
        a = self._cfg()
        if not a["active"]:
            # AI mode ended while the miner was stopped, and mining was started later (any way: button, phone,
            # Guardian): restore the clocks now. Cleared by mining_clocks; a reboot makes it unnecessary but harmless.
            if a.get("clocks_pending") and self.manager.running:
                self.mining_clocks("ai")
            return
        if self.phase != "ready":
            return
        if self.manager.desired == "mining":
            # mining was started by hand while in AI mode: AI mode is over; free the VRAM, leave the miner alone
            try:
                self.http(a["ollama_url"] + "/api/generate", {"model": a["model"], "keep_alive": 0}, timeout=30)
            except Exception as e:
                self.log.warning("unloading the model failed: %s", e)
            self._save(active=False, resume_mining=False)
            self.phase, self.message = "off", ""
            self.event("info", "ai", "AI mode OFF: mining was started manually")
            self.mining_clocks("ai")
            return
        self._check_mem_locks()
        loaded, _ = self.loaded()
        if loaded is None:
            return          # Ollama busy/unreachable this tick: no verdict, keep the miss count as it is
        if not loaded and self.images_recent(a):
            loaded = True   # the image shim unloads the chat model on purpose: making images is activity too
        self._misses = 0 if loaded else self._misses + 1
        if self._misses >= MISSES_TO_RESUME:
            with self._lock:
                self._wind_down("ai", reason=f"AI idle for {a['idle_min']} min")

    def _check_mem_locks(self):
        """AI mode wants full memory speed on both cards. A mining memory lock (nvidia-smi -lmc, e.g. the 3060's
        810 MHz) that lands after stock_clocks() - the miner's delayed lock, screen boost - would starve the model:
        a busy card whose memory sits far under its max is locked, so release it (-rmc). Checked every ~60 s."""
        now = time.monotonic()
        if now - getattr(self, "_mem_check_at", 0) < 60:
            return
        self._mem_check_at = now
        try:
            out = self.run(["nvidia-smi", "--query-gpu=pci.bus_id,name,utilization.gpu,clocks.mem,clocks.max.mem",
                            "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=15,
                           creationflags=CREATE_NO_WINDOW).stdout or ""
            for line in out.strip().splitlines():
                p = [x.strip() for x in line.split(",")]
                if len(p) == 5 and p[2].isdigit() and p[3].isdigit() and p[4].isdigit()                         and int(p[2]) >= 30 and int(p[3]) < int(p[4]) * 0.5:
                    self.run(["nvidia-smi", "-i", p[0], "-rmc"], capture_output=True, timeout=15,
                             creationflags=CREATE_NO_WINDOW)
                    self.event("info", "ai", f"AI mode: released a memory clock lock on the {p[1].replace('NVIDIA GeForce ', '')} ({p[3]} of {p[4]} MHz)")
        except Exception as e:
            self.log.warning("memory lock check failed: %s", e)

    def _loop(self):
        while not self._stop.wait(CHECK_S):
            try:
                self.tick()
            except Exception:
                self.log.exception("AI watcher tick failed")

    def start(self):
        if self._cfg().get("clocks_pending") and _uptime_s() < 900:
            self._save(clocks_pending=False)     # a fresh boot already cleared Afterburner's hold on the offsets
        if not self._thread:
            self._thread = threading.Thread(target=self._loop, name="ai-watch", daemon=True)
            self._thread.start()
            if self._cfg()["active"]:
                if self.ollama_up():       # restarted mid-session: make sure the AI isn't running on an OC
                    threading.Thread(target=self.stock_clocks, name="ai-stock", daemon=True).start()
                else:
                    # the PC rebooted with AI mode on: Ollama isn't running, so "ready" would be a lie and the
                    # watcher can't tell (an unreachable Ollama is "unknown", never a miss) - bring it all back up.
                    # I hit this 2026-11-05: phone message failed in 2 s after a reboot.
                    self.phase, self.message, self._misses = "starting", "starting the AI after a restart", 0
                    self.event("info", "ai", "AI mode was on at startup but Ollama isn't running: bringing it back up")
                    threading.Thread(target=self._bring_up, args=("ai",), name="ai-up", daemon=True).start()

    def stop(self):
        self._stop.set()
