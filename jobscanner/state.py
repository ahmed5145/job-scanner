"""Per-board bookkeeping across runs (boards-state.json).

- A poll that answered 2xx is a good poll: it resets the 404 streak, and a
  listing with 0 jobs adds to the empty streak (a listing with jobs resets it).
- A 404 / 410 adds to the gone streak; RETIRE_AFTER in a row retires the board.
- Any other failure (429, 5xx, timeouts, unreadable bodies) changes neither
  streak: the board is simply polled again next run.
- EMPTY_FLAG good polls in a row with 0 jobs flags the board (it keeps being polled).

- A poll the throttle breaker skipped (no request sent) changes nothing but last_skipped.
- A Workday board whose cluster refuses GitHub's runners is not called at all:
  needs_other_ip names the cluster, and nothing else changes. A later real poll clears it.
"""

import json
import os

RETIRE_AFTER = 4
EMPTY_FLAG = 6
GONE = {404, 410}


def load(path: str) -> dict:
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save(path: str, state: dict) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(state, f, sort_keys=True, separators=(",", ":"))


def record(state: dict, key: str, ok: bool, n_jobs: int | None, status: int | None, now: str,
           skipped: bool = False) -> dict:
    """skipped: the poll was never sent (a family's throttle breaker was open), so
    the board does not count as polled."""
    s = state.setdefault(key, {})
    if skipped:
        s["last_skipped"] = now
        return s
    s.pop("needs_other_ip", None)
    s.setdefault("first_polled", now)
    s["last_polled"] = now
    if ok:
        s["last_ok"] = now
        s["gone"] = 0
        s["empty"] = s.get("empty", 0) + 1 if n_jobs == 0 else 0
        s["flagged_empty"] = s["empty"] >= EMPTY_FLAG
    elif status in GONE:
        s["gone"] = s.get("gone", 0) + 1
        if s["gone"] >= RETIRE_AFTER:
            s["retired"] = f"HTTP {status} on {RETIRE_AFTER} polls in a row ({now})"
    else:
        s["last_failed"] = now
    return s


def note_needs_other_ip(state: dict, key: str, cluster: str, now: str) -> dict:
    """Not called this run: the board's Workday cluster refuses GitHub's runner IPs."""
    s = state.setdefault(key, {})
    s["needs_other_ip"] = cluster or "?"
    return s


def retired(state: dict, key: str) -> bool:
    return bool(state.get(key, {}).get("retired"))

