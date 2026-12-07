"""Per-board bookkeeping across runs (boards-state.json).

- A poll that answered 2xx is a good poll: it resets the 404 streak, and a
  listing with 0 jobs adds to the empty streak (a listing with jobs resets it).
- A 404 / 410 adds to the gone streak; RETIRE_AFTER in a row retires the board.
- Any other failure (429, 5xx, timeouts, unreadable bodies) changes neither
  streak: the board is simply polled again next run.
- EMPTY_FLAG good polls in a row with 0 jobs flags the board (it keeps being polled).

Cadence (three runs a day):
- A board is hot when one of its postings passed the title filter in the last
  HOT_DAYS days (last_match). Hot boards are polled every run.
- Every other board is cold and polled once a day: in the run whose slot
  (0, 1, 2) its key hashes to. A cold board is promoted to hot the moment a
  poll finds a match.
- A board never polled, or whose last real poll is more than OVERDUE_HOURS old
  (a missed or failed run), is due in any run, so every board is still polled
  at least daily.
"""

import hashlib
import json
import os
from datetime import datetime, timedelta

RETIRE_AFTER = 4
EMPTY_FLAG = 6
GONE = {404, 410}
HOT_DAYS = 60
RUNS_PER_DAY = 3
OVERDUE_HOURS = 30
_FMT = "%Y-%m-%dT%H:%M:%SZ"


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
    the board does not count as polled and stays due."""
    s = state.setdefault(key, {})
    if skipped:
        s["last_skipped"] = now
        return s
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


def retired(state: dict, key: str) -> bool:
    return bool(state.get(key, {}).get("retired"))


def record_match(state: dict, key: str, now: str) -> None:
    state.setdefault(key, {})["last_match"] = now


def _ago(now: str, then: str | None) -> timedelta | None:
    if not then:
        return None
    try:
        return datetime.strptime(now, _FMT) - datetime.strptime(then, _FMT)
    except ValueError:
        return None


def hot(state: dict, key: str, now: str) -> bool:
    age = _ago(now, state.get(key, {}).get("last_match"))
    return age is not None and age <= timedelta(days=HOT_DAYS)


def slot_of(key: str) -> int:
    """The run of the day (0, 1, 2) a cold board is polled in. Salted so it is
    independent of the board's shard."""
    return int(hashlib.sha256(("slot:" + key).encode("utf-8")).hexdigest()[:8], 16) % RUNS_PER_DAY


def run_slot(now: str) -> int:
    """Slot of a run from its UTC start time: runs start at about 01:37, 09:37 and
    17:37, so 01:00-08:59 is slot 0, 09:00-16:59 slot 1, 17:00-00:59 slot 2
    (a delayed run keeps its slot)."""
    hour = datetime.strptime(now, _FMT).hour
    return ((hour - 1) % 24) // 8


def due(state: dict, key: str, slot: int, now: str) -> bool:
    if retired(state, key):
        return False
    if hot(state, key, now) or slot_of(key) == slot:
        return True
    age = _ago(now, state.get(key, {}).get("last_polled"))
    return age is None or age > timedelta(hours=OVERDUE_HOURS)
