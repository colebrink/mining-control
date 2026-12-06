# Mining Control

Local control app for my two-GPU mining rig (RTX 5070 + RTX 3060). It replaced a pile of batch files with a web UI on my PC and phone.

## What it does

- **Start, stop and switch miners and coins.** It drives bzminer and SRBMiner. Power, core/memory clocks and fan are set per GPU, live where the miner's API allows it.
- **Guardian.** A watchdog that restarts the miner on crashes, hashrate drops or temperature limits, with a cap on restarts per hour.
- **Gaming mode.** Detects when I start a game and pauses mining, then resumes it afterward.
- **History.** Per-GPU hashrate, temperature and power in SQLite, with 1h/6h/24h/7d charts.
- **Earnings.** Pool stats, network difficulty and price feeds give an estimated daily income.
- **Alerts.** Web push and text notifications when something needs attention.
- **Phone app.** An installable PWA with login, reached over a private VPN.

## Stack

Python 3.14 standard library only (no pip packages), vanilla HTML/CSS/ES modules, SQLite. `SPEC.md` is the build spec I wrote for it.

## Running it

Needs Windows, Python 3.14 (no pip packages) and [BzMiner](https://github.com/bzminer/bzminer) or SRBMiner-Multi.

```
git clone https://github.com/colebrink/mining-control
cd mining-control
python server.py      # http://127.0.0.1:4100
```

The first run writes `settings.json` with the defaults from `settings.py` into `C:\Mining\control`
(set `CONTROL_HOME` to put it somewhere else). Edit it, or use the Settings page, to set your wallet,
pool, worker name and the folder your miner lives in, then restart.

Tests: `python -m unittest discover -s tests` (242 tests).

## License

MIT
