"""Board lists (boards/*.ndjson) and the importers that build them.

Each line is one board:
  {"company": "Acme", "ats": "greenhouse", "slug": "acme", "source": "...", "countries": ["US"]}
  {"company": "Acme", "ats": "workday", "wd_host": "acme.wd5", "wd_tenant": "acme", "wd_site": "External", ...}
"""

import glob
import hashlib
import json
import os
from collections import Counter

from .model import ATS_TYPES, board_key


def load(boards_dir: str) -> list[dict]:
    """Every board in boards_dir/*.ndjson, first occurrence of a key wins."""
    out, seen = [], set()
    for f in sorted(glob.glob(os.path.join(boards_dir, "*.ndjson"))):
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                b = json.loads(line)
                k = board_key(b)
                if b.get("ats") in ATS_TYPES and k not in seen:
                    seen.add(k)
                    out.append(b)
    return out


def shard_of(key: str, shards: int) -> int:
    """Stable shard for a board key (the same board lands on the same shard every run)."""
    return int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:8], 16) % shards


def write(path: str, boards: list[dict]) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for b in sorted(boards, key=board_key):
            f.write(json.dumps(b, ensure_ascii=False, sort_keys=True) + "\n")


# ---- career-ops employer registry (CC BY 4.0) -> boards/registry.ndjson

REGISTRY_ATS = {"greenhouse", "lever", "ashby", "smartrecruiters", "workable", "recruitee", "teamtailor",
                "personio", "workday"}


def registry_board(r: dict) -> dict | None:
    """A registry row as a board, or None (retired, an ATS we can't poll, or an EU
    Greenhouse / Lever board, which the US APIs here don't read)."""
    ats = r.get("ats", "")
    if r.get("retired") or ats not in REGISTRY_ATS:
        return None
    if ats in ("greenhouse", "lever") and r.get("region") == "eu":
        return None
    b = {"company": r.get("name") or r["board"], "ats": ats, "source": "career-ops registry"}
    if ats == "workday":
        parts = r["board"].split("/")
        if len(parts) != 3 or r.get("workday_host", "jobs") != "jobs":
            return None
        tenant, wd, site = parts
        b.update(wd_host=f"{tenant}.{wd}", wd_tenant=tenant, wd_site=site)
    elif ats == "personio":
        b["slug"] = r["board"] + (".jobs.personio.com" if r.get("region") == "com" else "")
    else:
        b["slug"] = r["board"]
    if r.get("countries"):
        b["countries"] = r["countries"]
    return b


def import_registry(employers_dir: str) -> tuple[list[dict], Counter]:
    out, seen, skipped = [], set(), Counter()
    for f in sorted(glob.glob(os.path.join(employers_dir, "boards", "*", "*.ndjson"))):
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                r = json.loads(line)
                b = registry_board(r)
                if not b:
                    skipped["retired" if r.get("retired") else r.get("ats", "?")] += 1
                    continue
                k = board_key(b)
                if k not in seen:
                    seen.add(k)
                    out.append(b)
    return out, skipped


def plain_board(e: dict, source: str) -> dict | None:
    """A board from another list ({company, ats_type|ats, ats_slug|slug, wd_*}),
    keeping only the pointer fields."""
    ats = (e.get("ats") or e.get("ats_type") or "").lower()
    if ats not in ATS_TYPES:
        return None
    b = {"company": e.get("company") or "", "ats": ats, "source": source}
    if ats == "workday":
        if not (e.get("wd_host") and e.get("wd_site")):
            return None
        b.update(wd_host=e["wd_host"], wd_tenant=e.get("wd_tenant") or e["wd_host"].split(".")[0],
                 wd_site=e["wd_site"])
    else:
        slug = e.get("slug") or e.get("ats_slug")
        if not slug:
            return None
        b["slug"] = slug
    return b
