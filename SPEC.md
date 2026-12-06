# Mining Control — build spec

A local control app for my Pearl (PRL) mining rig. It replaces the batch files with a
proper UI: start/stop the miner, choose which GPUs mine, set power / clocks / fan per GPU
(live, without restarting), profiles, a watchdog that restarts the miner on faults,
history charts, pool + earnings, and autostart at logon.

Everything lives in `C:\Mining\control\`. Python 3.14 stdlib only (no pip). Frontend is
vanilla HTML/CSS/ES-modules, no build step. Windows 11 only.

## The rig (facts, do not guess)

- bzminer v100.16 at `C:\Mining\bzminer\bzminer_v100.16_windows\bzminer.exe`.
  Its commented config template is `config.txt` in that folder (JSON with `//` comments).
  `--config <path>` loads another config file. It must run **elevated** (power limits need admin).
- Two NVIDIA GPUs, identified by PCI id everywhere:
  - `0000:01:00` RTX 5070 12GB (Blackwell). Power range 175–300 W (default 250). Current: 200 W, core +350, mem 0, fan fixed 75%.
  - `0000:10:00` RTX 3060 12GB (Ampere). Power range 100–170 W (default 170). Current: 100 W, core +225, mem 0, fan fixed 70%.
- Pool: `stratum+tcp://prl-us.kryptex.network:7048` (Kryptex PPS+ 3%, since 2026-11-18; was HeroMiners us:1200), pass `x`, algo `pearl`, worker `my-rig`,
  wallet `YOUR_PRL_WALLET`. Dev fee 1%.
- bzminer HTTP API on `http://127.0.0.1:4014` while it runs. Endpoints (sample JSON saved next to this
  spec in `samples/`): `/api/snapshot` (live per-device stats), `/api/gpus` (inventory incl. `mem_temp_c`,
  perf limit flags, fan rpm), `/api/oc` (GET ranges+values; **POST applies live**), `/status` (1.x compat),
  `/help` (docs). POST `/api/oc` body:
  `{"pci_id":"0000:01:00","core_offset_mhz":N,"mem_offset_mhz":N,"power_limit_w":N,"core_clock_mhz":N,"fan_pct":N|"auto"}`
  — omit `pci_id` for all devices, omit a field to leave it alone.
- Units: `/api/snapshot` hashrate is H/s (Pearl ~1.3e14 = 130 TH/s). `/status` clock_rate is kHz.
- Known bzminer behaviour: a **clean exit restores driver defaults on every card**; a **killed** process
  leaves offsets/fan/power on the cards. `bzminer --oc-reset` never exits. Enabling/disabling a device is
  config-only (`devices[].enabled`), so it needs a restart; power/offsets/fan change live via `/api/oc`.
  Fan `"t:70[60-100]"` (temperature target) is config-only; `/api/oc` fan takes a % or `"auto"`.
- Failure modes the watchdog must catch (all seen on this rig): device `status`/message containing
  `fault` ("GPU fault - not mining"); silent hang = device says Mining but hashrate 0 and power draw
  well under its limit for 2+ minutes; process dies; API stops answering; pool disconnected for minutes.
- HeroMiners account API: `https://pearl.herominers.com/api/stats_address?address=<wallet>` (slow/flaky,
  20 s timeout, treat failures as "stale, keep last"). `stats.hashrate_1h/6h/24h` are in pool units:
  real H/s = units × (snapshot `pools[0].difficulty` ÷ `workers[0].lastJobDifficulty`), fallback
  factor 9.01e15/2097152. `stats.balance`, `stats.paid`, `payments` amounts are ×1e-8 PRL.
  `payments` is a flat array alternating `"txhash:amount:fee:mixin"` strings and unix timestamps.
- WhatToMine `https://whattomine.com/coins.json` → `coins["Pearl"]` has `nethash`, `block_time`,
  `block_reward`, `exchange_rate` (BTC per PRL), `exchange_rate24`, `exchange_rate_vol`.
  BTC price: `https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd`.
  USD→CAD: `https://api.frankfurter.dev/v1/latest?base=USD&symbols=CAD`.
  Revenue per TH/s per day (USD) = (86400/block_time) × block_reward × (1e12/nethash) × exchange_rate × btc_usd.
- nvidia-smi is on PATH. Use it only as the data source when the miner is not running:
  `nvidia-smi --query-gpu=pci.bus_id,name,temperature.gpu,fan.speed,power.draw,power.limit,power.min_limit,power.max_limit,power.default_limit,clocks.sm,clocks.mem,utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits`
  (bus id comes back as `00000000:01:00.0` → normalise to `0000:01:00`).

## Files

```
C:\Mining\control\
  server.py        entry point. ThreadingHTTPServer on 127.0.0.1:4100. Serves static/ and /api/*.
                   CLI: --port N, --no-autostart, --install-autostart, --uninstall-autostart
  settings.py      load/save/validate settings.json (defaults below, atomic writes)
  miner.py         MinerManager: config generation, start/stop/restart/adopt, bzminer API client, GPU state merge
  gpu.py           nvidia-smi reader, PCI id normalisation
  guardian.py      watchdog thread
  external.py      HeroMiners / WhatToMine / BTC / FX with caching + persistence
  price.py         Pearl price history for the chart (CoinGecko pearl-2, cached; local price_samples fallback)
  store.py         SQLite history + events + price samples (data/history.sqlite)
  static/          index.html, app.js, styles.css, vendor/ (uPlot)
  settings.json    created on first run from DEFAULTS
  bzminer.config.json   regenerated at every miner start
  data/            history.sqlite, external-cache.json
  logs/            control.log (rotating, 5×2 MB), bzminer.log (miner stdout, truncated at each start; previous kept as bzminer.prev.log)
  samples/         API samples (reference only)
C:\Mining\Mining Control.bat   self-elevating launcher: start server hidden via pyw.exe, wait for /api/health, open browser
```

## Settings (settings.json) — defaults

```json
{
  "wallet": "YOUR_PRL_WALLET",
  "worker": "my-rig",
  "pool": {"url": "stratum+tcp://us.pearl.herominers.com:1200", "pass": "x", "algo": "pearl"},
  "bzminer_dir": "C:\\Mining\\bzminer\\bzminer_v100.16_windows",
  "bzminer_http_port": 4014,
  "show_miner_console": false,
  "safety": {"max_temp_c": 85, "sustain_s": 15},
  "autostart_mining": true,
  "autostart_delay_s": 30,
  "gpus": {
    "0000:01:00": {"label": "RTX 5070", "enabled": true, "power_w": 200, "core_offset": 350, "mem_offset": 0,
                   "fan": {"mode": "fixed", "pct": 75, "target_c": 70, "min_pct": 60, "max_pct": 100}},
    "0000:10:00": {"label": "RTX 3060", "enabled": true, "power_w": 100, "core_offset": 225, "mem_offset": 0,
                   "fan": {"mode": "fixed", "pct": 70, "target_c": 70, "min_pct": 40, "max_pct": 100}}
  },
  "profiles": {
    "Quiet":    {"0000:01:00": {"power_w": 175, "core_offset": 350, "fan": {"mode": "auto"}},   "0000:10:00": {"power_w": 100, "core_offset": 225, "fan": {"mode": "auto"}}},
    "Balanced": {"0000:01:00": {"power_w": 200, "core_offset": 350, "fan": {"mode": "fixed", "pct": 75}}, "0000:10:00": {"power_w": 100, "core_offset": 225, "fan": {"mode": "fixed", "pct": 70}}},
    "Max":      {"0000:01:00": {"power_w": 250, "core_offset": 350, "fan": {"mode": "fixed", "pct": 85}}, "0000:10:00": {"power_w": 130, "core_offset": 225, "fan": {"mode": "fixed", "pct": 70}}}
  },
  "guardian": {"enabled": true, "check_interval_s": 10, "stall_seconds": 120, "stall_power_fraction": 0.5,
               "api_timeout_restart_s": 60, "pool_disconnect_restart_s": 600,
               "max_restarts_per_hour": 4, "step_down_mhz": 25, "min_core_offset": 0},
  "history": {"sample_interval_s": 10, "retention_days": 30},
  "external": {"refresh_min": 10, "usd_cad_fallback": 1.41, "dev_fee": 0.01}
}
```

Fan modes: `auto` (driver control), `fixed` (pct), `target` (bzminer `t:<target_c>[<min>-<max>]`, config-only → restart required to change).
Unknown GPUs that appear (new card) get a default entry `{enabled:true, power_w:null(=driver default), core_offset:0, mem_offset:0, fan:{mode:"auto"}}`.

## Backend API (all JSON, no CORS headers, bind 127.0.0.1 only)

Security: every mutating request (POST) must carry header `X-Control: 1`; if an `Origin` header is present it must be `http://127.0.0.1:<port>` or `http://localhost:<port>`, else 403. GET never changes anything.

- `GET /api/health` → `{"ok":true,"version":"1.0","port":4100,"pid":N}`
- `GET /api/state` — the document the UI polls every 2 s:
  ```
  {
   "ts": unix_seconds,
   "miner": {"state":"stopped|starting|mining|stopping|faulted", "running":bool, "pid":N|null, "since":ts|null,
             "uptime_s":N, "version":"v100.16"|null, "adopted":bool, "restart_required":bool,
             "restart_reasons":["GPU enable/disable changed", ...], "last_exit":{"ts":..,"code":..,"reason":".."}|null},
   "summary": {"hashrate":H/s, "avg_hashrate":H/s, "accepted":N, "rejected":N, "stale":N, "power_w":N, "efficiency_hpw":N},
   "pool": {"connected":bool, "url":"..", "latency_ms":N, "difficulty":N, "height":N, "reconnects":N},
   "gpus": [ {
      "pci":"0000:01:00", "index":0, "name":"NVIDIA GeForce RTX 5070", "label":"RTX 5070", "present":true,
      "enabled":true, "mining":bool, "status":"Mining|Idle|Fault|..", "source":"bzminer|nvidia-smi",
      "hashrate":H/s, "avg_hashrate":H/s, "pool_hashrate":H/s, "accepted":N, "rejected":N, "stale":N,
      "temp_c":N, "mem_temp_c":N|null, "hotspot_c":N|null, "temp_limit_c":N|null,
      "power_w":N, "power_limit_w":N, "power_min_w":N, "power_max_w":N, "power_default_w":N,
      "fan_pct":N, "fan_rpm":N|null, "fan_auto":bool, "core_mhz":N, "mem_mhz":N, "core_offset":N, "mem_offset":N,
      "voltage_mv":N|null, "util_pct":N, "vram_used_mb":N, "vram_total_mb":N, "perf_limits":["power"], "pcie":{"gen":4,"width":16},
      "ranges": {"core_offset":[min,max], "mem_offset":[min,max], "power_w":[min,max]},
      "settings": {<the settings.gpus[pci] object>}
   } ],
   "guardian": {"enabled":bool, "last_check":ts, "restarts_last_hour":N, "last_action":"..", "state":"idle|watching|cooldown|gave_up"},
   "external": {"updated":ts|null, "stale":bool, "prl_usd":N, "prl_cad":N, "btc_usd":N, "usd_cad":N, "network_ths":N,
                "rev_per_ths_day_usd":N, "prl_change_24h_pct":N|null,
                "account": {"updated":ts|null, "hashrate_1h_ths":N, "hashrate_6h_ths":N, "hashrate_24h_ths":N, "balance_prl":N, "paid_prl":N,
                            "last_share":ts, "shares_good":N, "shares_stale":N, "shares_invalid":N,
                            "payments":[{"ts":..,"prl":..}] (last 20), "paid_24h_prl":N, "paid_7d_prl":N}},
   "earnings": {"basis_ths":N, "prl_day":N, "usd_day":N, "cad_day":N, "cad_month":N, "cad_year":N},
   "events": [ {"ts":..,"level":"info|warn|error","source":"miner|guardian|user|system","message":".."} ]  (last 30)
  }
  ```
  `earnings.basis_ths` = avg_hashrate over the last 10 min from history (fallback summary.avg_hashrate), net of dev fee.
- `GET /api/history?range=1h|6h|24h|7d` → `{"range":"1h","step_s":10,"t":[..],"total_hashrate":[..],"power_w":[..],
  "gpus":{"0000:01:00":{"hashrate":[..],"temp_c":[..],"mem_temp_c":[..],"power_w":[..],"fan_pct":[..],"core_mhz":[..]}}}`
  (nulls for gaps; bucket sizes 1h→10 s, 6h→60 s, 24h→300 s, 7d→1800 s; averages per bucket).
- `GET /api/price?days=1|7|30|90` → `{"coin":"pearl","currency":"usd","days":N,"points":[[ts_seconds, usd],...],"usd_cad":N,
  "current_usd":N,"change_pct":N|null,"source":"coingecko|local","updated":ts|null}` (price.py). Source: CoinGecko
  `coins/pearl-2/market_chart` fetched on demand with a 10 s timeout, cached 10 min per range in memory + `data/price-cache.json`;
  ≤ 400 points. Fallback (`source:"local"`): the app's own `prl_usd` sampled every external refresh into `price_samples(ts, usd)`
  (one row per 10 min, kept 120 days). `change_pct` is first→last over the served range. Never touches `/api/state`.
- `GET /api/events?limit=200` → `{"events":[...]}`
- `GET /api/log?lines=300` → `{"lines":[...]}` tail of logs/bzminer.log
- `POST /api/miner/start|stop|restart` → `{"ok":true,"state":".."}` (start is rejected with 409 when no GPU is enabled)
- `POST /api/gpu/<pci>` body: any of `{"enabled":bool,"power_w":N,"core_offset":N,"mem_offset":N,"fan":{...},"label":".."}` plus optional `"restart":true`.
  Validates against ranges, saves settings, applies live via `/api/oc` when the miner runs and the field is live-applicable.
  Returns `{"ok":true,"applied_live":[...fields],"restart_required":bool,"restart_reasons":[...]}`. If `restart:true` and required → restarts.
- `GET /api/settings` / `POST /api/settings` (partial merge; wallet/worker/pool/safety/autostart/show_miner_console/guardian/external changes) → wallet/pool/safety/worker changes set `restart_required`.
- `GET /api/profiles` / `POST /api/profiles` `{"name":"..","gpus":{...}}` (create/update) / `DELETE`-style `POST /api/profiles/delete {"name"}` / `POST /api/profiles/apply {"name":"..","restart":bool}` (applies each GPU's fields like /api/gpu).
- `POST /api/guardian` `{"enabled":bool}`
- `POST /api/autostart` `{"enabled":bool}` → creates/removes scheduled task "Pearl Mining Control" (`schtasks /Create /TN "Pearl Mining Control" /SC ONLOGON /RL HIGHEST /F /TR "\"<pyw.exe>\" -3 \"C:\Mining\control\server.py\""`, delay 30 s via `/DELAY 0000:30`); `GET /api/autostart` reports `{"installed":bool}` (parse `schtasks /Query /TN ... /FO LIST`).
- `POST /api/gpu/<pci>/reset` → driver defaults for that card (offsets 0, power default, fan auto) via /api/oc, and saves.
- Errors: `{"ok":false,"error":"human readable"}` with 4xx/5xx.

## MinerManager behaviour

- **Config generation** (`bzminer.config.json`): parse the template `config.txt` as JSONC (strip `//` comments outside strings, tolerate trailing commas; unit-test on the real file), then set:
  `http_enabled:true, http_address:"127.0.0.1", http_port:<bzminer_http_port>, cpu_metrics:false` (avoids the WinRing0 kernel driver),
  `device_types:{nvidia:true, amd:false, intel:false, cpu:false}`, `safety` from settings (`max_temp_c`, `sustain_s`),
  `pools:[{url,wallet,worker,pass,algo,ssl_verify:false,user:"",devices:"",cpu_threads:0,cpu_affinity:"",proxy_port:0}]`,
  `oc` all "" and `reset:false`, `log.file:""`,
  `devices:[{pci,name,enabled,intensity:0,core_clock_offset:"350",memory_clock_offset:"0",power_limit:"200",lock_core_clock:"0",lock_memory_clock:"",fan_speed:""|"75"|"t:70[60-100]"} ...]`
  for every GPU in settings (OC values are strings, as the template does it; `power_limit:""` when null).
- **start()**: refuse if already running; regenerate config; `Popen([exe,"--config",path], cwd=bzminer_dir, stdout=stderr=logs/bzminer.log, creationflags=CREATE_NEW_PROCESS_GROUP | (CREATE_NEW_CONSOLE if show_miner_console else CREATE_NO_WINDOW))`;
  state `starting` until `/api/snapshot` answers (timeout 60 s → treat as failed start, event, state `faulted`). Log an event.
- **stop()**: state `stopping`; if the API answers, POST `/api/oc` with no pci: `{"core_offset_mhz":0,"mem_offset_mhz":0,"fan_pct":"auto"}` plus per-device `power_limit_w: power_default_w`; wait 1.5 s;
  `terminate()`, wait 10 s, `kill()` if needed; then belt-and-braces `nvidia-smi -i <bus> -pl <default>` and `nvidia-smi -i <bus> -rgc` for each present GPU (ignore errors). State `stopped`. Event.
- **adopt()**: on server start, if `bzminer.exe` is already running (find PID via `tasklist /FI "IMAGENAME eq bzminer.exe" /FO CSV`) and its API answers, treat it as running with `adopted:true` (stop/restart must still work: stop uses the PID with `taskkill /PID /F` after the OC reset).
- **apply_gpu(pci, changes)**: validate (`power_w` in ranges, offsets in ranges, fan pct 0–100), save; if running and GPU enabled: POST `/api/oc` for `power_w`/`core_offset`/`mem_offset`/`fan(auto|fixed)`; `enabled` and `fan.target` changes set `restart_required` with a reason. Never restart implicitly unless `restart:true`.
- **GPU state merge**: bzminer running → devices from `/api/snapshot` (by `pci_id`), enrich from `/api/gpus` (`mem_temp_c`, `hotspot_temp_c`, fan rpm, `extra["temp.limit.gpu"]`, `voltage.core`, `perf.limit.*` true flags, pcie) and `/api/oc` (ranges). Disabled GPUs don't appear in the snapshot: still list them (from `/api/gpus` if present there, else nvidia-smi) with `mining:false, status:"Disabled"`. Miner stopped → nvidia-smi for all, status `Idle`, hashrates 0. Cache the last ranges per pci in settings-adjacent `data/ranges.json` so validation works when stopped.
- Poll bzminer every 2 s from one background thread; `/api/state` serves the cached merge (never blocks on upstream). External data refreshes in its own thread.

## Guardian (guardian.py)

Thread, every `check_interval_s` while enabled. Only acts when the manager's desired state is "mining" (i.e. the user started it and did not stop it). Triggers, each producing an event with the reason:
1. process gone (pid dead) → restart.
2. API unreachable for `api_timeout_restart_s` while the process lives → restart.
3. any enabled GPU with status/message containing `fault` or `error` → restart, and remember the pci.
4. silent hang: GPU `mining` true, `hashrate == 0` and `power_w < stall_power_fraction × power_limit_w` continuously for `stall_seconds` (ignore the first 90 s after a start) → restart, remember the pci.
5. pool disconnected continuously for `pool_disconnect_restart_s` → restart.
Restart budget: if `restarts_last_hour >= max_restarts_per_hour` → don't restart; set miner state `faulted`, guardian `gave_up`, event level error. A later manual start resets the budget.
Step-down: when the same pci caused 2 restarts within an hour, lower that GPU's `core_offset` by `step_down_mhz` (not below `min_core_offset`), save it, and say so in the event. Cooldown 60 s after any restart.

## Store (store.py)

SQLite WAL. Tables `gpu_samples(ts, pci, hashrate, temp_c, mem_temp_c, power_w, fan_pct, core_mhz, core_offset, power_limit_w)`, `rig_samples(ts, hashrate, power_w, mining)`, `events(ts, level, source, message, data)`.
Sample every `sample_interval_s` (write both tables), prune older than `retention_days` once an hour. History query buckets by `range` as above, using AVG per bucket; return nulls for empty buckets.

## Launcher (`C:\Mining\Mining Control.bat`)

```
@echo off
net session >nul 2>&1 || (powershell -Command "Start-Process -FilePath '%~f0' -Verb RunAs" & exit /b)
REM if the server already answers, just open the browser
powershell -NoProfile -Command "try{(Invoke-WebRequest http://127.0.0.1:4100/api/health -UseBasicParsing -TimeoutSec 2)|Out-Null;exit 0}catch{exit 1}" && (start "" http://127.0.0.1:4100/ & exit /b)
start "" /min "%LOCALAPPDATA%\Microsoft\WindowsApps\pyw.exe" -3 "C:\Mining\control\server.py"
powershell -NoProfile -Command "for($i=0;$i -lt 40;$i++){try{(Invoke-WebRequest http://127.0.0.1:4100/api/health -UseBasicParsing -TimeoutSec 1)|Out-Null;exit 0}catch{Start-Sleep -m 500}};exit 1"
start "" http://127.0.0.1:4100/
```
server.py: single instance (if the port is taken and `/api/health` answers, exit 0 quietly). On start: adopt an existing miner; else if `autostart_mining` and not `--no-autostart`, start mining after `autostart_delay_s`. Log to logs/control.log. Handle Ctrl+C / service stop by leaving the miner running (the miner is independent of the UI server).

## Frontend (static/)

Single page, ES modules, no framework, no build, **no runtime network dependency other than the backend**. Charts: vendor uPlot into `static/vendor/` (`https://cdn.jsdelivr.net/npm/uplot@1.6.31/dist/uPlot.min.js` and `uPlot.min.css`); if the download fails, implement a small canvas line chart instead. Poll `/api/state` every 2 s (pause when the tab is hidden), `/api/history` on range change and every 60 s. Show a "backend unreachable" banner when polling fails.

Layout (desktop first, works down to 900 px):
1. **Top bar**: app name + rig name, miner status pill (Stopped / Starting / Mining / Stopping / Faulted / Restart required), Start / Stop / Restart buttons (Stop and Restart confirm), total hashrate, est. CAD/day, PRL price with 24 h change, pool latency, uptime, guardian dot.
2. **Stat tiles**: Hashrate (with 1 h sparkline + pool-side 24 h), Power & efficiency (TH/s per W), Earnings (CAD/day, CAD/month, PRL/day, basis note), Pool account (pending balance, last payout time+amount, shares good/stale/invalid, 24 h paid).
2b. **Pearl price panel** (`js/price.js`, right after the tiles): uPlot line of `/api/price` with 24h / 7d / 30d / 90d tabs, the current price large (USD + CAD), the range change coloured, a "local samples" badge when CoinGecko is down. Right side (stacked on phones): **earnings calculator** — hashrate TH/s (default: the rig's gross 10-min average; the fee is applied by the calculator so an untouched calculator equals the Earnings tile), PRL price USD (default live, "reset to live"), USD→CAD (default live) → PRL / CAD / USD per day, week (×7), month (×30.44), after the dev fee, using `rev_per_ths_day_usd / prl_usd` from `/api/state` (today's difficulty + block reward). Typed inputs persist in localStorage (`mc.calc`); empty = follow live.
3. **GPU cards** (grid, one per GPU): header with label (editable inline), full name, enabled toggle, status pill, source badge when nvidia-smi; big hashrate + avg + pool-side; meters: core temp (colour by temp_limit_c), memory temp, power draw vs limit, fan % (+rpm), core clock (+offset), VRAM; perf-limit chips ("power capped", "thermal") when true; 1 h sparklines (hashrate, temp). **Controls**: power limit slider (min..max from ranges, step 5, shows W and "default"), core offset slider+number (−300..+500 step 5, clamped to ranges), memory offset (−500..+1500 step 50), fan mode segmented control (Auto / Fixed / Target) with pct or target+min/max inputs, "Apply" (disabled until dirty; applies live and toasts "Applied live" or "Saved — restart required" with a Restart button), "Reset to defaults". Disabling a GPU opens a confirm ("needs a miner restart — restart now / later").
4. **Charts panel**: range tabs 1h/6h/24h/7d; chart A hashrate per GPU + total; chart B temps per GPU with a power toggle. Legend with current values.
5. **Profiles**: chips Quiet / Balanced / Max (+ user ones), "Apply" with confirm listing what changes, "Save current as…", delete for user profiles.
6. **Guardian panel**: toggle, state, restarts last hour, last action, editable thresholds.
7. **Events & log**: tabs "Events" (level-coloured, newest first, filter) and "Miner log" (monospace tail, auto-scroll toggle).
8. **Settings drawer** (gear): wallet, worker, pool URL, safety max temp, autostart mining, "Start with Windows" (calls /api/autostart), show miner console; save → toast; changes needing restart show the restart banner.

Design: dark "mission control". Tokens on `:root`: `--bg:#0b0e14; --panel:#111722; --panel-2:#161d2a; --line:#1f2836; --text:#e8edf5; --dim:#8a96a8; --accent:#3ddc84; --amber:#f5b83d; --red:#ff5d5d; --blue:#5aa7ff; --violet:#a78bfa`. Font: `Inter, "Segoe UI", system-ui, sans-serif`, tabular numerals everywhere numbers appear, `ui-monospace, Consolas` for logs. 12 px radius cards, 1 px `--line` borders, subtle inner highlight, no heavy shadows. Status colours: green mining, amber starting/warn/restart required, red fault/stopped-unexpectedly, dim stopped. Numbers animate on change (short opacity/translate), never bounce. Inline SVG favicon. Keep the whole UI readable at a glance from across the room: hashrate and temps are the biggest numbers on screen.

## Testing rules for agents (the rig is LIVE, mining real money)

- Do **not** run `bzminer.exe`, do **not** POST to `http://127.0.0.1:4014/api/oc`, do **not** kill bzminer, and do not call the control app's `/api/miner/*`, `/api/gpu/*` or profile-apply endpoints against the live miner. Read-only GETs against `127.0.0.1:4014` are fine.
- Run the control server unelevated for tests with `--port 4199 --no-autostart`; it will *adopt* the running miner and serve real read-only data. Stop it when done (`taskkill` by PID; never kill python processes you did not start).
- Write unit tests where cheap (JSONC parser on the real config.txt, config generation, range validation, history bucketing, HeroMiners payments parsing, guardian trigger logic with fake snapshots). `python -m unittest discover -s C:\Mining\control\tests`.
- The frontend may be verified in the Claude browser against the port-4199 server or a mock JSON fixture.
