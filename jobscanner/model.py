"""Boards, postings and their identities."""

import html
import re
from datetime import date, datetime, timedelta, timezone

ATS_TYPES = ("greenhouse", "lever", "ashby", "smartrecruiters", "workable", "recruitee", "teamtailor",
             "personio", "workday")


def board_key(b: dict) -> str:
    """'ats:slug', or 'workday:<tenant.wdN>:<site>'. Lower-case, so one board has one key."""
    ats = (b.get("ats") or "").lower()
    if ats == "workday":
        return f"workday:{(b.get('wd_host') or '').lower()}:{(b.get('wd_site') or '').lower()}"
    return f"{ats}:{(b.get('slug') or '').lower()}"


def posting_id(ats: str, job_id: str, url: str) -> str:
    """Stable identity of one posting: the ATS's own job id when there is one, else its URL."""
    return f"{ats}:{job_id}" if job_id else f"url:{url}"


_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def html_text(raw: str) -> str:
    return _WS.sub(" ", _TAG.sub(" ", html.unescape(raw or ""))).strip()


def iso_date(value) -> str | None:
    """YYYY-MM-DD from ISO-8601 text or epoch seconds / milliseconds; None when unknown."""
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            n = float(value)
            return datetime.fromtimestamp(n / 1000 if n > 1e11 else n, tz=timezone.utc).date().isoformat()
        txt = str(value).strip().replace("Z", "+00:00")
        return (date.fromisoformat(txt) if len(txt) == 10 else datetime.fromisoformat(txt).date()).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def rfc822_date(value: str) -> str | None:
    from email.utils import parsedate_to_datetime
    try:
        return parsedate_to_datetime(value).date().isoformat()
    except (TypeError, ValueError):
        return None


def days_ago_date(days: int | None, today: date | None = None) -> str | None:
    if days is None:
        return None
    return ((today or datetime.now(timezone.utc).date()) - timedelta(days=days)).isoformat()


def posting(board: dict, title: str, url: str, location: str = "", job_id: str = "",
            posted_at: str | None = None, posted_at_approx: bool = False) -> dict:
    """One posting as the dataset publishes it (first_seen is added at merge)."""
    ats = board["ats"]
    job_id = str(job_id or "").strip()
    url = (url or "").strip()
    return {
        "id": posting_id(ats, job_id, url),
        "board": board_key(board),
        "ats": ats,
        "company": (board.get("company") or "").strip(),
        "title": (title or "").strip(),
        "location": (location or "").strip(),
        "url": url,
        "ats_job_id": job_id,
        "posted_at": posted_at,
        "posted_at_approx": bool(posted_at_approx and posted_at),
    }
