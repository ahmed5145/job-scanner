"""The title filter (data/title-filter.json): keeps entry-level and graduate
software titles, drops senior, non-full-time and non-software ones."""

import json
import re
from functools import lru_cache
from pathlib import Path

DEFAULT = Path(__file__).resolve().parent.parent / "data" / "title-filter.json"


@lru_cache(maxsize=None)
def _compiled(path: str) -> dict:
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    rx = {k: re.compile(cfg[k], re.I) for k in ("role_require", "include", "generic_role", "grad_scheme")}
    rx["exclude"] = re.compile("|".join(cfg["exclude"] + [cfg["not_fulltime"], cfg["seniority"]]), re.I)
    return rx


def match_kind(title: str, path: str | Path = DEFAULT) -> str | None:
    """'strong' (an early-career or graduate-scheme signal), 'generic' (a plain
    software-role title) or None (filtered out)."""
    t = (title or "").replace("_", " ")
    if not t.strip():
        return None
    rx = _compiled(str(path))
    if rx["exclude"].search(t):
        return None
    if rx["grad_scheme"].search(t):
        return "strong"
    if not rx["role_require"].search(t):
        return None
    if rx["include"].search(t):
        return "strong"
    if rx["generic_role"].search(t):
        return "generic"
    return None
