"""job-scanner command line.

  python -m jobscanner poll  --shard 3 --shards 16 --out out/      # poll one shard
  python -m jobscanner merge --shards 16 --in out/ --previous prev/postings.jsonl.gz \
                             --state prev/boards-state.json --publish publish/
  python -m jobscanner import-registry <career-ops>/employers      # -> boards/registry.ndjson
  python -m jobscanner import-boards boards.json --source discovered --out boards/discovered.ndjson
"""

import argparse
import gzip
import json
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from . import boards as boards_mod
from . import state as state_mod
from .model import board_key
from .pollers import POLLERS
from .pool import family, run_polls
from .titles import match_kind

SCHEMA = 1
CARRY_DAYS = 3  # a failed board's postings are carried over from the last snapshot for this long


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_jsonl(path: str) -> list[dict]:
    if not path or not os.path.exists(path):
        return []
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt", encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def _write_jsonl(path: str, rows: list[dict]) -> None:
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "wt", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")


def _tenant(b: dict) -> str | None:
    """The board's own host, for ATSes that give every employer one (Workday)."""
    return f"{b['wd_host']}.myworkdayjobs.com".lower() if b.get("ats") == "workday" and b.get("wd_host") else None


def poll_shard(all_boards: list[dict], st: dict, shard: int, shards: int, run_polls_fn=run_polls,
               slot: int | None = None, now: str | None = None) -> tuple:
    """Poll this shard's due boards (state.due); slot None polls every live board."""
    now = now or now_iso()
    mine = [b for b in all_boards if boards_mod.shard_of(board_key(b), shards) == shard
            and not state_mod.retired(st, board_key(b))
            and (slot is None or state_mod.due(st, board_key(b), slot, now))]
    tasks = [(i, family(b["ats"]), (lambda b=b: POLLERS[b["ats"]](b)), _tenant(b)) for i, b in enumerate(mine)]
    postings, report = [], []
    for r in run_polls_fn(tasks):
        b = mine[r["key"]]
        entry = {"board": board_key(b), "ats": b["ats"], "ok": r["ok"], "status": r.get("status"),
                 "seconds": round(r["seconds"], 2), "waited": round(r.get("waited", 0.0), 2),
                 "throttled": r["throttled"],
                 "skipped": bool(r.get("skipped")), "hot": state_mod.hot(st, board_key(b), now)}
        if r["ok"]:
            jobs = r["value"] or []
            entry["jobs"] = len(jobs)
            for p in jobs:
                kind = match_kind(p["title"])
                if kind:
                    postings.append(dict(p, match=kind))
        else:
            entry["error"] = r["error"]
        report.append(entry)
    return postings, report


def merge(shard_dir: str, shards: int, all_boards: list[dict], previous: list[dict], st: dict, now: str) -> tuple:
    """(postings, manifest, state) for one pass. Boards whose shard never reported,
    or whose poll failed, keep their postings from the previous snapshot (up to
    CARRY_DAYS since last seen), so a failed poll never drops data."""
    reports, fresh, got = [], [], set()
    for i in range(shards):
        rp, pp = os.path.join(shard_dir, f"report-{i}.json"), os.path.join(shard_dir, f"postings-{i}.jsonl")
        if os.path.exists(rp):
            got.add(i)
            with open(rp, encoding="utf-8") as f:
                reports += json.load(f)
            fresh += _read_jsonl(pp)
    ok_boards = {r["board"] for r in reports if r["ok"]}
    for r in reports:
        state_mod.record(st, r["board"], r["ok"], r.get("jobs"), r.get("status"), now, r.get("skipped", False))
    for p in fresh:
        state_mod.record_match(st, p["board"], now)  # a match promotes the board to hot
    polled = {r["board"] for r in reports}
    prev_by_id = {p["id"]: p for p in previous}
    out, seen = [], set()
    for p in fresh:
        if p["id"] in seen:
            continue
        seen.add(p["id"])
        old = prev_by_id.get(p["id"])
        out.append(dict(p, first_seen=(old or {}).get("first_seen", now), last_seen=now))
    cutoff = (datetime.strptime(now, "%Y-%m-%dT%H:%M:%SZ") - timedelta(days=CARRY_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    carried = not_due = 0
    for p in previous:
        if p["id"] in seen or p["board"] in ok_boards or state_mod.retired(st, p["board"]):
            continue
        if p.get("last_seen", "") >= cutoff:
            seen.add(p["id"])
            out.append(p)
            if p["board"] in polled:
                carried += 1
            else:
                not_due += 1
    out.sort(key=lambda p: (p["board"], p["id"]))
    by_ats = defaultdict(Counter)
    for r in reports:
        c = by_ats[r["ats"]]
        c["polled"] += 1
        c["ok" if r["ok"] else "failed"] += 1
        c["throttled"] += r["throttled"]
        c["skipped_breaker"] += bool(r.get("skipped"))
        c["polled_hot" if r.get("hot") else "polled_cold"] += 1
        c["poll_seconds"] += r["seconds"]
        if not r["ok"]:
            c[f"failed_{r.get('status') or 'other'}"] += 1
    for p in out:
        by_ats[p["ats"]]["postings"] += 1
    keys = {board_key(b) for b in all_boards}
    live = [k for k in keys if not state_mod.retired(st, k)]
    n_hot = sum(1 for k in live if state_mod.hot(st, k, now))
    manifest = {
        "schema": SCHEMA, "generated_at": now,
        "shards": {"expected": shards, "reported": len(got), "missing": sorted(set(range(shards)) - got)},
        "boards": {"listed": len(keys),
                   "retired": sum(1 for k in keys if state_mod.retired(st, k)),
                   "polled": len(reports), "ok": len(ok_boards), "failed": len(reports) - len(ok_boards),
                   "flagged_empty": sum(1 for k in keys if st.get(k, {}).get("flagged_empty")),
                   "hot": n_hot, "cold": len(live) - n_hot,
                   "polled_hot": sum(1 for r in reports if r.get("hot")),
                   "polled_cold": sum(1 for r in reports if not r.get("hot")),
                   "skipped_breaker": sum(1 for r in reports if r.get("skipped"))},
        "postings": {"total": len(out), "carried_over": carried, "kept_not_due": not_due},
        "by_ats": {a: {k: (round(v, 1) if isinstance(v, float) else v) for k, v in c.items()}
                   for a, c in sorted(by_ats.items())},
    }
    return out, manifest, st


def board_health(all_boards: list[dict], st: dict) -> dict:
    keys = sorted(board_key(b) for b in all_boards)
    return {"retired": {k: st[k]["retired"] for k in keys if st.get(k, {}).get("retired")},
            "flagged_empty": [k for k in keys if st.get(k, {}).get("flagged_empty")]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="jobscanner")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("poll")
    p.add_argument("--shard", type=int, required=True)
    p.add_argument("--shards", type=int, required=True)
    p.add_argument("--boards", default="boards")
    p.add_argument("--state", default="")
    p.add_argument("--out", required=True)
    p.add_argument("--slot", default="auto",
                   help="run of the day for cold boards: 0, 1, 2, auto (from the UTC hour) or all (poll every board)")
    m = sub.add_parser("merge")
    m.add_argument("--shards", type=int, required=True)
    m.add_argument("--in", dest="shard_dir", required=True)
    m.add_argument("--boards", default="boards")
    m.add_argument("--previous", default="")
    m.add_argument("--state", default="")
    m.add_argument("--publish", required=True)
    r = sub.add_parser("import-registry")
    r.add_argument("employers")
    r.add_argument("--out", default="boards/registry.ndjson")
    i = sub.add_parser("import-boards")
    i.add_argument("path")
    i.add_argument("--source", required=True)
    i.add_argument("--out", required=True)
    a = ap.parse_args(argv)

    if a.cmd == "poll":
        os.makedirs(a.out, exist_ok=True)
        t0 = time.monotonic()
        now = now_iso()
        slot = None if a.slot == "all" else state_mod.run_slot(now) if a.slot == "auto" else int(a.slot)
        postings, report = poll_shard(boards_mod.load(a.boards), state_mod.load(a.state), a.shard, a.shards,
                                      slot=slot, now=now)
        _write_jsonl(os.path.join(a.out, f"postings-{a.shard}.jsonl"), postings)
        with open(os.path.join(a.out, f"report-{a.shard}.json"), "w", encoding="utf-8") as f:
            json.dump(report, f)
        print(f"shard {a.shard}/{a.shards} slot {slot}: {len(report)} boards "
              f"({sum(x['hot'] for x in report)} hot), {sum(x['ok'] for x in report)} ok, "
              f"{len(postings)} postings, {time.monotonic() - t0:.0f} s")
    elif a.cmd == "merge":
        os.makedirs(a.publish, exist_ok=True)
        now = now_iso()
        all_boards = boards_mod.load(a.boards)
        out, manifest, st = merge(a.shard_dir, a.shards, all_boards, _read_jsonl(a.previous),
                                  state_mod.load(a.state), now)
        _write_jsonl(os.path.join(a.publish, "postings.jsonl.gz"), out)
        state_mod.save(os.path.join(a.publish, "boards-state.json"), st)
        with open(os.path.join(a.publish, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=1)
        with open(os.path.join(a.publish, "board-health.json"), "w", encoding="utf-8") as f:
            json.dump(board_health(all_boards, st), f, indent=1)
        print(json.dumps(manifest["boards"]), json.dumps(manifest["postings"]))
    elif a.cmd == "import-registry":
        bs, skipped = boards_mod.import_registry(a.employers)
        boards_mod.write(a.out, bs)
        print(f"{len(bs)} boards -> {a.out}; skipped {dict(skipped.most_common())}")
    elif a.cmd == "import-boards":
        with open(a.path, encoding="utf-8") as f:
            data = json.load(f)
        rows = data if isinstance(data, list) else data.get("boards") or data.get("companies") or []
        bs = [b for b in (boards_mod.plain_board(e, a.source) for e in rows) if b]
        boards_mod.write(a.out, bs)
        print(f"{len(bs)} boards -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
