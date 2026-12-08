"""The paced job: the ATSes that throttle across boards, polled from one runner,
one request at a time per group, with a minimum gap and backoff.

Groups:
- Workday, per cluster: hosts are <tenant>.<cluster>.myworkdayjobs.com, and
  Workday throttles by cluster (wd1, wd5, wd12, ...), not by tenant. Gap 12 s
  (env SCANNER_WORKDAY_GAP).
- Recruitee, one group: every board's API sits behind Recruitee's shared API.
  Gap 2 s (env SCANNER_RECRUITEE_GAP).
- Personio, one group: the same for Personio's XML feeds. Gap 1 s
  (env SCANNER_PERSONIO_GAP): it was throttled far less than Recruitee
  (5% of polls at 16 concurrent, against Recruitee's 67%).

On Actions each group runs as its own job (one runner per group; `paced-plan`
lists them, `poll-paced --group` polls one). Run locally without --group, the
groups run in parallel, one thread each. Inside a group, requests go one at a
time and start at least the group's gap apart. A 429 doubles that group's gap
(up to BACKOFF_MAX); any other answer resets it. After STOP_AFTER 429s in a row
the group stops for this run: its remaining boards are reported as skipped (no
request sent), like the throttle breaker in pool.py.

Workday clusters that refuse GitHub's runner IPs outright (BLOCKED_ON_ACTIONS:
every request refused in a test on 2026-12-07, robots.txt included, at normal
and slow pacing) are never called from GitHub Actions. Their boards are reported
as "needs_other_ip": not failed, not empty. SCANNER_WORKDAY_SKIP (a comma list,
or "none") overrides the set, for a runner on another network.

The Workday search uses Workday's searchText ("engineer"), which cuts most boards
to one page; see pollers.workday.
"""

import os
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from . import pollers
from . import state as state_mod
from .model import board_key
from .pool import status_of

FAMILIES = ("workday", "recruitee", "personio")
BLOCKED_ON_ACTIONS = frozenset({"wd1", "wd3", "wd5", "wd103"})
GAP = float(os.environ.get("SCANNER_WORKDAY_GAP") or 12)
GAPS = {"workday": GAP,
        "recruitee": float(os.environ.get("SCANNER_RECRUITEE_GAP") or 2),
        "personio": float(os.environ.get("SCANNER_PERSONIO_GAP") or 1)}
BACKOFF_MAX = 120.0
STOP_AFTER = 6


def cluster_of(b: dict) -> str:
    """'wd5' for wd_host 'acme.wd5'."""
    return (b.get("wd_host") or "").lower().rsplit(".", 1)[-1]


def group_of(b: dict) -> str:
    """'workday:wd12', 'recruitee', 'personio'."""
    return f"workday:{cluster_of(b)}" if b.get("ats") == "workday" else b.get("ats", "")


def group_id(group: str) -> str:
    """A group's name for job, artifact and file names: 'workday:wd12' -> 'workday-wd12'."""
    return group.replace(":", "-")


def gap_of(group: str) -> float:
    return GAPS.get(group.split(":")[0].split("-")[0], GAP)


def plan(all_boards: list[dict], st: dict, blocked: frozenset, families=FAMILIES) -> tuple[dict, list[dict]]:
    """({group id: live boards to poll}, needs_other_ip report entries) for one pass."""
    by_group, needs = defaultdict(list), []
    for b in all_boards:
        if b.get("ats") not in families or state_mod.retired(st, board_key(b)):
            continue
        if b["ats"] == "workday" and cluster_of(b) in blocked:
            needs.append(_entry(b, needs_other_ip=True, error="needs a non-GitHub IP"))
        else:
            by_group[group_id(group_of(b))].append(b)
    return dict(sorted(by_group.items())), needs


def expected_minutes(group: str, boards: int) -> float:
    """Wall time with no throttling: one request per board, the group's gap apart
    (Workday boards past one page add a request each, so treat Workday's as a floor)."""
    return round(boards * gap_of(group) / 60, 1)


def blocked_clusters(env=None) -> frozenset:
    env = os.environ if env is None else env
    v = (env.get("SCANNER_WORKDAY_SKIP") or "").strip().lower()
    if v:
        return frozenset() if v == "none" else frozenset(x.strip() for x in v.split(",") if x.strip())
    return BLOCKED_ON_ACTIONS if env.get("GITHUB_ACTIONS") == "true" else frozenset()


class ClusterStopped(Exception):
    """STOP_AFTER throttled answers in a row: no more requests to this group this run."""


class ClusterPace:
    """Spacing and backoff for one group. Used by one thread at a time."""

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
            self.gap = min(self.backoff_max, max(self.gap, 1.0) * 2)
            self.next = max(self.next, self.clock() + self.gap)
            self.stopped = self.in_a_row >= self.stop_after
        elif status is not None:
            self.in_a_row = 0
            self.gap = self.base
            self.next = min(self.next, self.clock() + self.base)


def one_request(fn):
    """A poller that sends one request per board, run under a pace."""
    def poll(b, pace):
        pace.wait()
        try:
            value = fn(b)
        except Exception as e:
            pace.answer(status_of(e))
            raise
        pace.answer(200)
        return value
    return poll


def default_poll(b, pace):
    if b.get("ats") == "workday":
        return pollers.workday(b, pace)
    return one_request(pollers.POLLERS[b["ats"]])(b, pace)


def _entry(b: dict, **kw) -> dict:
    e = {"board": board_key(b), "ats": b.get("ats"), "group": group_of(b), "ok": False, "status": None,
         "seconds": 0.0, "waited": 0.0, "throttled": 0, "skipped": False}
    if b.get("ats") == "workday":
        e["cluster"] = cluster_of(b)
    e.update(kw)
    return e


def poll_cluster(boards: list[dict], pace: ClusterPace, poll=None) -> tuple[list, list]:
    """(jobs per board as (board, jobs), report entries) for one group, in order."""
    poll = poll or default_poll
    found, report = [], []
    for b in boards:
        if pace.stopped:
            report.append(_entry(b, status=429, skipped=True,
                                 error="skipped: group stopped after repeated 429s"))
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


def _default_pace(group: str) -> ClusterPace:
    return ClusterPace(gap=gap_of(group))


def poll_paced(all_boards: list[dict], st: dict, blocked=None, pace_factory=None, poll=None,
               families=FAMILIES, groups=None) -> tuple[list[tuple], list[dict]]:
    """Poll every live board of `families`. Returns ((board, jobs) pairs, report entries).
    pace_factory(group id) -> ClusterPace. groups: only these group ids (one job's
    share on Actions); the needs_other_ip entries then come from paced-plan instead."""
    blocked = blocked_clusters() if blocked is None else blocked
    pace_factory = pace_factory or _default_pace
    by_group, report = plan(all_boards, st, blocked, families)
    if groups is not None:
        by_group, report = {g: bs for g, bs in by_group.items() if g in set(groups)}, []
    found = []
    if by_group:
        with ThreadPoolExecutor(max_workers=len(by_group)) as ex:
            futs = [ex.submit(poll_cluster, bs, pace_factory(g), poll) for g, bs in sorted(by_group.items())]
            for f in futs:
                fnd, rep = f.result()
                found += fnd
                report += rep
    return found, report
