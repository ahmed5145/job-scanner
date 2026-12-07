"""Concurrent polling with a global cap, per-family and per-tenant limits, 429
backoff and a throttle breaker.

Boards on one ATS share that ATS's API host, so the main limit is per host
family. Workday is different: every tenant has its own host
(company.wdN.myworkdayjobs.com), so on top of the family cap each tenant host
gets at most one request at a time.

A 429 or 503 puts the whole family on a cooldown (Retry-After when sent, else
5 s doubling to 2 min) and the board is retried once; throttled twice, the poll
is returned as a failure (never as empty). After BREAKER_AFTER polls in a row in
one family end throttled, the family's breaker opens: its remaining polls fail
at once with status 429 (no request sent) instead of each waiting out a
cooldown, so a throttled family cannot stretch the run. Every BREAKER_PROBE
seconds one poll is let through as a probe; a success closes the breaker.

    results = run_polls([(key, family, fn), (key, family, fn, tenant_host), ...])
    # each: {'key', 'family', 'ok', 'value' | 'error', 'status', 'seconds', 'waited', 'throttled', 'skipped'}

'seconds' is time spent in requests; 'waited' is time spent queued for a slot or a cooldown.
"""

import contextlib
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

GLOBAL_CAP = 32
PER_HOST = 4
# Concurrent Workday polls per runner. Measured on GitHub-hosted runners the
# Workday 429s are per source IP (the runner's), not per tenant or per wdN
# cluster: 87% of polls were throttled even one at a time, so the default stays
# 1. A runner on another network can raise it with SCANNER_WORKDAY_CAP.
WORKDAY_CAP = max(1, int(os.environ.get("SCANNER_WORKDAY_CAP", "1") or 1))
# Concurrent polls per family on one runner. The JSON APIs ran at these levels
# with no 429s on a 540-board live sample (2026-12-07); the throttle breaker
# stops a family that does get throttled from stretching the run.
PER_HOST_OVERRIDES = {"greenhouse.io": 8, "ashbyhq.com": 8, "lever.co": 6, "smartrecruiters.com": 6,
                      "recruitee.com": 6, "personio.de": 4, "teamtailor.com": 3, "workable.com": 2,
                      "myworkdayjobs.com": WORKDAY_CAP}
# Families whose boards each live on their own host: at most PER_TENANT requests per tenant host.
PER_TENANT_FAMILIES = {"myworkdayjobs.com"}
PER_TENANT = 1
BACKOFF_BASE, BACKOFF_MAX = 5.0, 120.0
THROTTLE = {429, 503}
BREAKER_AFTER = 6
BREAKER_PROBE = 300.0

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
                 clock=time.monotonic, breaker_after: int = BREAKER_AFTER, breaker_probe: float = BREAKER_PROBE,
                 per_tenant: int = PER_TENANT, tenant_families=None):
        self.per_host = per_host
        self.overrides = dict(PER_HOST_OVERRIDES if overrides is None else overrides)
        self.per_tenant = per_tenant
        self.tenant_families = set(PER_TENANT_FAMILIES if tenant_families is None else tenant_families)
        self.sems: dict[str, threading.Semaphore] = {}
        self.tenant_sems: dict[str, threading.Semaphore] = {}
        self.until: dict[str, float] = {}
        self.strikes: dict[str, int] = {}
        self.run_of_throttled: dict[str, int] = {}
        self.open_since: dict[str, float] = {}
        self.probing: set[str] = set()
        self.breaker_after, self.breaker_probe = breaker_after, breaker_probe
        self.lock = threading.Lock()
        self.sleep, self.clock = sleep, clock

    def sem(self, fam: str) -> threading.Semaphore:
        with self.lock:
            if fam not in self.sems:
                self.sems[fam] = threading.Semaphore(self.overrides.get(fam, self.per_host))
            return self.sems[fam]

    def tenant_sem(self, fam: str, host: str | None):
        """The per-tenant semaphore, or None when this family has no per-tenant limit."""
        if not host or fam not in self.tenant_families:
            return None
        k = host.lower()
        with self.lock:
            if k not in self.tenant_sems:
                self.tenant_sems[k] = threading.Semaphore(self.per_tenant)
            return self.tenant_sems[k]

    def admit(self, fam: str) -> bool:
        """False when the family's breaker is open and this poll is not the probe."""
        with self.lock:
            since = self.open_since.get(fam)
            if since is None:
                return True
            if fam not in self.probing and self.clock() - since >= self.breaker_probe:
                self.probing.add(fam)
                self.open_since[fam] = self.clock()
                return True
            return False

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

    def finished(self, fam: str, throttled_out: bool) -> None:
        """A poll ended: throttled out (failed on throttling) or not."""
        with self.lock:
            self.probing.discard(fam)
            if throttled_out:
                n = self.run_of_throttled[fam] = self.run_of_throttled.get(fam, 0) + 1
                if n >= self.breaker_after and fam not in self.open_since:
                    self.open_since[fam] = self.clock()
            else:
                self.run_of_throttled[fam] = 0
                self.open_since.pop(fam, None)

    def breaker_open(self, fam: str) -> bool:
        with self.lock:
            return fam in self.open_since


def run_polls(tasks, global_cap: int = GLOBAL_CAP, gate: HostGate | None = None) -> list[dict]:
    gate = gate or HostGate()

    def one(task):
        key, fam, fn = task[:3]
        host = task[3] if len(task) > 3 else None
        t0, busy, throttled, err = time.monotonic(), 0.0, 0, None
        if not gate.admit(fam):
            return {"key": key, "family": fam, "ok": False, "error": "skipped: throttle breaker open for this family",
                    "status": 429, "seconds": 0.0, "waited": 0.0, "throttled": 0, "skipped": True}
        tsem = gate.tenant_sem(fam, host)
        for attempt in (1, 2):
            gate.wait(fam)
            if attempt == 2 and gate.breaker_open(fam):
                break
            # Tenant slot first, so a poll waiting on its tenant never holds a family slot.
            with (tsem or contextlib.nullcontext()), gate.sem(fam):
                t1 = time.monotonic()
                try:
                    value = fn()
                    busy += time.monotonic() - t1
                    gate.ok(fam)
                    gate.finished(fam, False)
                    return {"key": key, "family": fam, "ok": True, "value": value, "status": 200,
                            "seconds": busy, "waited": time.monotonic() - t0 - busy, "throttled": throttled,
                            "skipped": False}
                except Exception as e:  # noqa: BLE001 - returned, never raised
                    busy += time.monotonic() - t1
                    err = e
            if status_of(err) in THROTTLE:
                throttled += 1
                gate.throttled(fam, err)
                if attempt == 1:
                    continue
            break
        gate.finished(fam, status_of(err) in THROTTLE)
        return {"key": key, "family": fam, "ok": False, "error": f"{type(err).__name__}: {err}"[:300],
                "status": status_of(err), "seconds": busy, "waited": time.monotonic() - t0 - busy,
                "throttled": throttled, "skipped": False}

    with ThreadPoolExecutor(max_workers=max(1, global_cap)) as ex:
        return list(ex.map(one, tasks))
