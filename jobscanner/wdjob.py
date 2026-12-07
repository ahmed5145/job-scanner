"""The Workday job: every Workday board, polled from one runner, paced per cluster.

Workday hosts are <tenant>.<cluster>.myworkdayjobs.com, and Workday throttles
by cluster (wd1, wd5, wd12, ...), not by tenant. So:

- Boards are grouped by cluster. Clusters run in parallel (one thread each);
  inside a cluster, requests go one at a time and start at least GAP seconds
  apart (12 s; env SCANNER_WORKDAY_GAP).
- A 429 doubles that cluster's gap (up to BACKOFF_MAX); any other answer resets
  it. After STOP_AFTER 429s in a row the cluster stops for this run: its
  remaining boards are reported as skipped (no request sent), like the throttle
  breaker in pool.py.
- Clusters that refuse GitHub's runner IPs outright (BLOCKED_ON_ACTIONS: every
  request refused in a test on 2026-12-07, robots.txt included, at normal and
  slow pacing) are never called from GitHub Actions. Their boards are reported
  as "needs_other_ip": not failed, not empty. SCANNER_WORKDAY_SKIP (a comma list,
  or "none") overrides the set, for a runner on another network.

The search uses Workday's searchText ("engineer"), which cuts most boards to one
page; see pollers.workday.
"""

import os
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from . import pollers
from . import state as state_mod
from .model import board_key
from .pool import status_of

BLOCKED_ON_ACTIONS = frozenset({"wd1", "wd3", "wd5", "wd103"})
GAP = float(os.environ.get("SCANNER_WORKDAY_GAP") or 12)
BACKOFF_MAX = 120.0
STOP_AFTER = 6


def cluster_of(b: dict) -> str:
    """'wd5' for wd_host 'acme.wd5'."""
    return (b.get("wd_host") or "").lower().rsplit(".", 1)[-1]


def blocked_clusters(env=None) -> frozenset:
    env = os.environ if env is None else env
    v = (env.get("SCANNER_WORKDAY_SKIP") or "").strip().lower()
    if v:
        return frozenset() if v == "none" else frozenset(x.strip() for x in v.split(",") if x.strip())
    return BLOCKED_ON_ACTIONS if env.get("GITHUB_ACTIONS") == "true" else frozenset()


class ClusterStopped(Exception):
    """STOP_AFTER throttled answers in a row: no more requests to this cluster this run."""


class ClusterPace:
    """Spacing and backoff for one cluster. Used by one thread at a time."""

    def __init__(self, gap: float = GAP, clock=time.monotonic, sleep=time.sleep,
                 backoff_max: float = BACKOFF_MAX, stop_after: int = STOP_AFTER):
        self.base, self.gap, self.next = gap, gap, 0.0
        self.clock, self.sleep = clock, sleep
        self.backoff_max, self.stop_after = backoff_max, stop_after
        self.in_a_row, self.stopped, self.waited, self.requests, self.throttled = 0, False, 0.0, 0, 0

    def wait(self) -> None:
        if self.stopped:
            raise ClusterStopped(f"{self.stop_after} throttled answers in a row")
        now = self.clock()
        if self.next > now:
            self.sleep(self.next - now)
            self.waited += self.next - now
        self.next = max(now, self.next) + self.gap
        self.requests += 1

    def answer(self, status: int | None) -> None:
        if status == 429:
            self.throttled += 1
            self.in_a_row += 1
            self.gap = min(self.backoff_max, self.gap * 2)
            self.next = max(self.next, self.clock() + self.gap)
            self.stopped = self.in_a_row >= self.stop_after
        elif status is not None:
            self.in_a_row = 0
            self.gap = self.base
            self.next = min(self.next, self.clock() + self.base)


def _entry(b: dict, **kw) -> dict:
    e = {"board": board_key(b), "ats": "workday", "cluster": cluster_of(b), "ok": False, "status": None,
         "seconds": 0.0, "waited": 0.0, "throttled": 0, "skipped": False}
    e.update(kw)
    return e


def poll_cluster(boards: list[dict], pace: ClusterPace, poll=None) -> tuple[list, list]:
    """(jobs per board as (board, jobs), report entries) for one cluster, in order."""
    poll = poll or pollers.workday
    found, report = [], []
    for b in boards:
        if pace.stopped:
            report.append(_entry(b, status=429, skipped=True,
                                 error="skipped: cluster stopped after repeated 429s"))
            continue
        w0, t0, th0 = pace.waited, time.monotonic(), pace.throttled
        try:
            jobs = poll(b, pace)
            busy = time.monotonic() - t0 - (pace.waited - w0)
            report.append(_entry(b, ok=True, status=200, jobs=len(jobs), seconds=round(max(busy, 0.0), 2),
                                 waited=round(pace.waited - w0, 2), throttled=pace.throttled - th0))
            found.append((b, jobs))
        except ClusterStopped as e:
            report.append(_entry(b, status=429, skipped=True, error=f"skipped: {e}"))
        except Exception as e:  # noqa: BLE001 - returned, never raised
            busy = time.monotonic() - t0 - (pace.waited - w0)
            report.append(_entry(b, status=status_of(e), error=f"{type(e).__name__}: {e}"[:300],
                                 seconds=round(max(busy, 0.0), 2), waited=round(pace.waited - w0, 2),
                                 throttled=pace.throttled - th0))
    return found, report


def poll_workday(all_boards: list[dict], st: dict, blocked=None, pace_factory=ClusterPace,
                 poll=None) -> tuple[list[tuple], list[dict]]:
    """Poll every live Workday board. Returns ((board, jobs) pairs, report entries)."""
    blocked = blocked_clusters() if blocked is None else blocked
    by_cluster, report = defaultdict(list), []
    for b in all_boards:
        if b.get("ats") != "workday" or state_mod.retired(st, board_key(b)):
            continue
        c = cluster_of(b)
        if c in blocked:
            report.append(_entry(b, needs_other_ip=True, error="needs a non-GitHub IP"))
        else:
            by_cluster[c].append(b)
    found = []
    if by_cluster:
        with ThreadPoolExecutor(max_workers=len(by_cluster)) as ex:
            futs = [ex.submit(poll_cluster, bs, pace_factory(), poll) for _, bs in sorted(by_cluster.items())]
            for f in futs:
                fnd, rep = f.result()
                found += fnd
                report += rep
    return found, report
