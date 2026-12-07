"""Concurrent polling with a global cap, a per-host-family limit and 429 backoff.

Boards on one ATS share that ATS's API host, so the limit that matters is per
host family, not per board. A 429 or 503 puts the whole family on a cooldown
(Retry-After when sent, else 5 s doubling to 2 min) and the board is retried
once; throttled twice, the poll is returned as a failure (never as empty).

    results = run_polls([(key, family, fn), ...])
    # each: {'key', 'family', 'ok', 'value' | 'error', 'status', 'seconds', 'throttled'}
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

GLOBAL_CAP = 16
PER_HOST = 4
# Concurrent polls per family on one runner. Workday is kept lowest.
PER_HOST_OVERRIDES = {"myworkdayjobs.com": 1, "personio.de": 2, "teamtailor.com": 3, "workable.com": 2}
BACKOFF_BASE, BACKOFF_MAX = 5.0, 120.0
THROTTLE = {429, 503}

FAMILIES = {"greenhouse": "greenhouse.io", "lever": "lever.co", "ashby": "ashbyhq.com",
            "smartrecruiters": "smartrecruiters.com", "workable": "workable.com", "recruitee": "recruitee.com",
            "teamtailor": "teamtailor.com", "personio": "personio.de", "workday": "myworkdayjobs.com"}


def family(ats: str) -> str:
    return FAMILIES.get((ats or "").lower(), (ats or "other").lower())


def status_of(e: BaseException) -> int | None:
    cur = e
    while cur is not None:
        resp = getattr(cur, "response", None)
        if resp is not None and getattr(resp, "status_code", None):
            return resp.status_code
        cur = cur.__cause__
    return None


def _retry_after(e: BaseException) -> float | None:
    resp = getattr(e, "response", None)
    try:
        v = resp.headers.get("Retry-After") if resp is not None else None
        return min(float(v), BACKOFF_MAX) if v else None
    except (TypeError, ValueError):
        return None


class HostGate:
    def __init__(self, per_host: int = PER_HOST, overrides: dict | None = None, sleep=time.sleep,
                 clock=time.monotonic):
        self.per_host = per_host
        self.overrides = dict(PER_HOST_OVERRIDES if overrides is None else overrides)
        self.sems: dict[str, threading.Semaphore] = {}
        self.until: dict[str, float] = {}
        self.strikes: dict[str, int] = {}
        self.lock = threading.Lock()
        self.sleep, self.clock = sleep, clock

    def sem(self, fam: str) -> threading.Semaphore:
        with self.lock:
            if fam not in self.sems:
                self.sems[fam] = threading.Semaphore(self.overrides.get(fam, self.per_host))
            return self.sems[fam]

    def wait(self, fam: str) -> None:
        while True:
            with self.lock:
                left = self.until.get(fam, 0) - self.clock()
            if left <= 0:
                return
            self.sleep(min(left, 5.0))

    def throttled(self, fam: str, e: BaseException) -> None:
        with self.lock:
            n = self.strikes[fam] = self.strikes.get(fam, 0) + 1
            delay = _retry_after(e) or min(BACKOFF_BASE * 2 ** (n - 1), BACKOFF_MAX)
            self.until[fam] = max(self.until.get(fam, 0), self.clock() + delay)

    def ok(self, fam: str) -> None:
        with self.lock:
            if self.strikes.get(fam):
                self.strikes[fam] -= 1


def run_polls(tasks, global_cap: int = GLOBAL_CAP, gate: HostGate | None = None) -> list[dict]:
    gate = gate or HostGate()

    def one(task):
        key, fam, fn = task
        t0, throttled, err = time.monotonic(), 0, None
        for attempt in (1, 2):
            gate.wait(fam)
            with gate.sem(fam):
                try:
                    value = fn()
                    gate.ok(fam)
                    return {"key": key, "family": fam, "ok": True, "value": value, "status": 200,
                            "seconds": time.monotonic() - t0, "throttled": throttled}
                except Exception as e:  # noqa: BLE001 - returned, never raised
                    err = e
            if status_of(err) in THROTTLE:
                throttled += 1
                gate.throttled(fam, err)
                if attempt == 1:
                    continue
            break
        return {"key": key, "family": fam, "ok": False, "error": f"{type(err).__name__}: {err}"[:300],
                "status": status_of(err), "seconds": time.monotonic() - t0, "throttled": throttled}

    with ThreadPoolExecutor(max_workers=max(1, global_cap)) as ex:
        return list(ex.map(one, tasks))
