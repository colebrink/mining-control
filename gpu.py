"""gpu.py - nvidia-smi reader and PCI id normalisation.

nvidia-smi is only the data source when the miner is not running (and the belt-and-braces reset in stop()).
"""
from __future__ import annotations

import re
import subprocess

NVSMI_FIELDS = ("pci.bus_id,name,temperature.gpu,fan.speed,power.draw,power.limit,power.min_limit,"
                "power.max_limit,power.default_limit,clocks.sm,clocks.mem,utilization.gpu,memory.used,memory.total")
NVSMI_QUERY = ["nvidia-smi", f"--query-gpu={NVSMI_FIELDS}", "--format=csv,noheader,nounits"]

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_PCI_RE = re.compile(r"^(?:([0-9a-fA-F]{1,8}):)?([0-9a-fA-F]{1,2}):([0-9a-fA-F]{1,2})(?:\.([0-9a-fA-F]))?$")
PCI_CANON_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}$")  # what normalize_pci() produces for a real id


def normalize_pci(s: str) -> str:
    """'00000000:01:00.0' / '0000:01:00' / '1:0' -> '0000:01:00' (lower-case hex, 4-digit domain)."""
    s = (s or "").strip()
    m = _PCI_RE.match(s)
    if not m:
        return s.lower()
    domain, bus, dev = m.group(1) or "0", m.group(2), m.group(3)
    return f"{int(domain, 16) & 0xFFFF:04x}:{int(bus, 16):02x}:{int(dev, 16):02x}"


def bus_id_for_nvsmi(pci: str) -> str:
    """'0000:01:00' -> '00000000:01:00.0' (the -i form nvidia-smi accepts)."""
    p = normalize_pci(pci)
    dom, bus, dev = p.split(":")
    return f"{int(dom, 16):08X}:{bus.upper()}:{dev.upper()}.0"


def _f(v):
    v = (v or "").strip()
    if v in ("", "[N/A]", "N/A", "[Not Supported]", "[Unknown Error]", "[Insufficient Permissions]"):
        return None
    try:
        return float(v)
    except ValueError:
        return None


def parse_nvidia_smi_csv(text: str) -> list[dict]:
    """Parse the csv,noheader,nounits output of NVSMI_QUERY into dicts keyed like the state document."""
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 14:
            continue
        # a GPU name could in theory contain a comma; re-join the middle if so
        if len(parts) > 14:
            extra = len(parts) - 14
            parts = [parts[0], ", ".join(parts[1:2 + extra])] + parts[2 + extra:]
        (bus, name, temp, fan, pdraw, plim, pmin, pmax, pdef, csm, cmem, util, mused, mtotal) = parts
        out.append({
            "pci": normalize_pci(bus),
            "name": name,
            "temp_c": _f(temp),
            "fan_pct": _f(fan),
            "power_w": _f(pdraw),
            "power_limit_w": _f(plim),
            "power_min_w": _f(pmin),
            "power_max_w": _f(pmax),
            "power_default_w": _f(pdef),
            "core_mhz": _f(csm),
            "mem_mhz": _f(cmem),
            "util_pct": _f(util),
            "vram_used_mb": _f(mused),
            "vram_total_mb": _f(mtotal),
        })
    return out


def run(cmd: list[str], timeout: float = 10.0) -> subprocess.CompletedProcess:
    """Run a console tool without flashing a window (the server may run under pyw.exe)."""
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                          creationflags=CREATE_NO_WINDOW, encoding="utf-8", errors="replace")


def query_nvidia_smi(timeout: float = 10.0) -> list[dict]:
    """Return parsed GPU rows, or [] on any failure (never raises)."""
    try:
        cp = run(NVSMI_QUERY, timeout=timeout)
        if cp.returncode != 0:
            return []
        return parse_nvidia_smi_csv(cp.stdout)
    except Exception:
        return []


def reset_card(pci: str, default_power_w=None, timeout: float = 10.0) -> list[str]:
    """Belt-and-braces after a stop: `nvidia-smi -i <bus> -pl <default>`, `-rgc` and `-rmc`. Errors ignored;
    returns notes."""
    notes = []
    bus = bus_id_for_nvsmi(pci)
    if default_power_w:
        try:
            cp = run(["nvidia-smi", "-i", bus, "-pl", str(int(round(default_power_w)))], timeout=timeout)
            notes.append(f"pl rc={cp.returncode}")
        except Exception as e:
            notes.append(f"pl error {e}")
    for flag in ("-rgc", "-rmc"):
        try:
            cp = run(["nvidia-smi", "-i", bus, flag], timeout=timeout)
            notes.append(f"{flag[1:]} rc={cp.returncode}")
        except Exception as e:
            notes.append(f"{flag[1:]} error {e}")
    return notes


def set_power_limit(pci: str, watts, timeout: float = 10.0) -> bool:
    """`nvidia-smi -i <bus> -pl <W>` (needs admin). True on success."""
    try:
        return run(["nvidia-smi", "-i", bus_id_for_nvsmi(pci), "-pl", str(int(round(watts)))], timeout=timeout).returncode == 0
    except Exception:
        return False


def lock_memory_clock(pci: str, mhz, timeout: float = 10.0) -> bool:
    """`-lmc <mhz>,<mhz>` to pin the memory clock, `-rmc` (mhz 0) to release it (needs admin). True on success."""
    bus = bus_id_for_nvsmi(pci)
    cmd = ["nvidia-smi", "-i", bus, "-lmc", f"{int(mhz)},{int(mhz)}"] if mhz else ["nvidia-smi", "-i", bus, "-rmc"]
    try:
        return run(cmd, timeout=timeout).returncode == 0
    except Exception:
        return False
