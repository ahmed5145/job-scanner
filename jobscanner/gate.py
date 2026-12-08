"""Skip a scheduled run that duplicates one that already did its work.

Two triggers start the scheduled runs: GitHub's own cron (kept as a backup) and an
external scheduler calling the workflow_dispatch API with inputs.source=scheduled.
Both runs get the run-name "<workflow> (scheduled)". When both fire for one slot,
the workflow's concurrency group queues the second until the first finishes; this
gate then sees the finished run and skips the work job.

Rule: a scheduled run is skipped when another scheduled run of the same workflow,
created in the last WINDOW_HOURS, completed with its work job successful. A run
that failed, was cancelled or was itself skipped doesn't count, so a duplicate
after a failure runs as a retry. Manual runs (Actions tab, no source input) are
never skipped and never cause a skip.

Usage on Actions (needs actions: read):
  python -m jobscanner.gate --work-job publish --scheduled "$IS_SCHEDULED"
Writes skip=true|false to $GITHUB_OUTPUT.
"""

import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

WINDOW_HOURS = 6   # slots are 8 hours apart; GitHub's cron can run hours late
API = "https://api.github.com"


def _parse(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def duplicate_of(runs: list[dict], jobs_of, this_id: int, work_job: str, now: datetime,
                 window_hours: float = WINDOW_HOURS) -> dict | None:
    """The earlier scheduled run that makes this one a duplicate, or None.
    jobs_of(run_id) -> the run's jobs (dicts with name and conclusion)."""
    since = now - timedelta(hours=window_hours)
    for r in runs:
        if r.get("id") == this_id or not str(r.get("display_title", "")).endswith("(scheduled)"):
            continue
        if _parse(r["created_at"]) < since:
            continue
        if r.get("status") != "completed" or r.get("conclusion") != "success":
            continue
        if any(j.get("name") == work_job and j.get("conclusion") == "success" for j in jobs_of(r["id"])):
            return r
    return None


def _get(path: str, token: str) -> dict:
    req = urllib.request.Request(API + path, headers={"Authorization": f"Bearer {token}",
                                                      "Accept": "application/vnd.github+json",
                                                      "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--work-job", required=True, help="the job whose success means the slot's work is done")
    ap.add_argument("--scheduled", default="false", help="'true' for a cron or external-scheduler run")
    a = ap.parse_args(argv)
    skip = False
    if a.scheduled == "true":
        repo, run_id, token = os.environ["GITHUB_REPOSITORY"], int(os.environ["GITHUB_RUN_ID"]), \
            os.environ["GITHUB_TOKEN"]
        now = datetime.now(timezone.utc)
        wid = _get(f"/repos/{repo}/actions/runs/{run_id}", token)["workflow_id"]
        since = (now - timedelta(hours=WINDOW_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        runs = _get(f"/repos/{repo}/actions/workflows/{wid}/runs?per_page=30&created=%3E%3D{since}",
                    token)["workflow_runs"]
        dup = duplicate_of(runs, lambda rid: _get(f"/repos/{repo}/actions/runs/{rid}/jobs", token)["jobs"],
                           run_id, a.work_job, now)
        if dup:
            skip = True
            print(f"Skipping: scheduled run {dup['id']} (created {dup['created_at']}) already did this slot's work.")
    if not skip:
        print("Running." if a.scheduled == "true" else "Manual run: no duplicate check.")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"skip={'true' if skip else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
