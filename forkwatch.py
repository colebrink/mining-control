"""forkwatch.py - watch Pearl's GitHub for the FP8 hard fork so it never arrives as a surprise.

Every past Pearl fork went live within ~1-24 h of its PR merging, so the merge is the real warning.
Checks every 30 min (3 unauthenticated GitHub API calls; the limit is 60/h):
  1. PR #311 "feat(fp8): certificate-v4 + mining": open / merged.
  2. node/chaincfg/params.go on master: is an FP8 fork height set?
  3. the latest node release: does it mention FP8 / certificate v4?
Status: quiet -> merged (fork likely within a day) -> scheduled (height known, ETA from the chain height).
A status change is written to the event log (and stays on the card until it changes again).
"""
from __future__ import annotations

import base64
import json
import os
import re
import threading
import time

from external import http_get_json

REPO = "pearl-research-labs/pearl"
PR = 311
API = "https://api.github.com/repos/" + REPO
CHECK_S = 30 * 60
RANK = {"unknown": 0, "quiet": 1, "merged": 2, "scheduled": 3}
HEIGHT_RE = re.compile(r"(?i)\bfp8\w*height\w*\s*[:=]\s*(\d+)")


MAINNET_RE = re.compile(r"(?s)var\s+MainNetParams\s*=\s*Params\{(.*?)\n\}")


def parse_fork_height(params_go: str):
    """Mainnet FP8 fork height from params.go, else None. Only the MainNetParams block counts: regtest/simnet set
    Fp8ForkHeight: 1 (active from genesis) on the FP8 branch, which must not read as 'scheduled'."""
    m = MAINNET_RE.search(params_go or "")
    if not m:
        return None
    hs = [int(x.group(1)) for x in HEIGHT_RE.finditer(m.group(1))]
    hs = [h for h in hs if h > 1]
    return max(hs) if hs else None


class ForkWatch:
    def __init__(self, cache_path: str, log, event, fetch=http_get_json, clock=time.time):
        self.cache_path, self.log, self.event, self.fetch, self.clock = cache_path, log, event, fetch, clock
        self._stop = threading.Event()
        self._thread = None
        self.state = {"status": "unknown", "checked": None, "pr": {}, "release": {}, "fork_height": None,
                      "error": "", "status_since": None}
        try:
            with open(cache_path, encoding="utf-8") as f:
                self.state.update(json.load(f))
        except Exception:
            pass

    def start(self):
        if not self._thread:
            self._thread = threading.Thread(target=self._loop, name="forkwatch", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.check()
            except Exception as e:
                self.state["error"] = str(e)
                self.log.exception("fork check failed")
            self._stop.wait(CHECK_S)

    def _get(self, path):
        return self.fetch(API + path, timeout=20)

    def check(self) -> dict:
        pr = self._get(f"/pulls/{PR}")
        params = self._get("/contents/node/chaincfg/params.go")
        try:
            rel = self._get("/releases/latest")
        except Exception:
            rel = {}
        src = base64.b64decode(params.get("content", "")).decode("utf-8", "replace") if isinstance(params, dict) else ""
        height = parse_fork_height(src)
        body = (rel or {}).get("body") or ""
        new = {
            "pr": {"state": pr.get("state"), "merged": bool(pr.get("merged")), "merged_at": pr.get("merged_at"),
                   "updated_at": pr.get("updated_at"), "title": pr.get("title"), "url": pr.get("html_url")},
            "release": {"tag": (rel or {}).get("tag_name"), "published_at": (rel or {}).get("published_at"),
                        "mentions_fp8": bool(re.search(r"(?i)\bfp8\b|certificate[- ]?v4", body))},
            "fork_height": height, "checked": self.clock(), "error": "",
        }
        status = "scheduled" if height else ("merged" if new["pr"]["merged"] else "quiet")
        old = self.state.get("status")
        if status != old:
            new["status_since"] = self.clock()
            if RANK.get(status, 0) > RANK.get(old, 0) and old != "unknown":
                msg = {"merged": "Pearl FP8 fork PR #311 was MERGED - past forks went live within ~24 h. "
                                 "Update the miner when a release ships; the 3060 likely stops earning on Pearl.",
                       "scheduled": f"Pearl FP8 fork height is SET in the code: block {height}. Check the ETA on "
                                    f"the fork card and have the miner updated before it."}.get(status)
                if msg:
                    self.event("warn", "fork", msg)
            elif old == "unknown":
                self.event("info", "fork", f"fork watcher: status {status}")
        self.state.update(new, status=status)
        try:
            tmp = self.cache_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f)
            os.replace(tmp, self.cache_path)
        except Exception:
            self.log.exception("fork cache write failed")
        return self.state

    def doc(self, chain_height=None, block_time_s=None) -> dict:
        d = dict(self.state)
        h = d.get("fork_height")
        if h and chain_height and block_time_s:
            d["blocks_left"] = max(0, int(h) - int(chain_height))
            d["eta_ts"] = self.clock() + d["blocks_left"] * float(block_time_s)
        return d
