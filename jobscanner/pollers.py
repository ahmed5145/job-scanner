"""One poller per ATS. Each reads a board's public listing and returns every
posting on it (the title filter runs afterwards). Any non-2xx, timeout or
unreadable body raises, so a failed poll is never mistaken for an empty board.

Endpoints (all public, no credentials):
  greenhouse       boards-api.greenhouse.io/v1/boards/<slug>/jobs
  lever            api.lever.co/v0/postings/<slug>?mode=json
  ashby            api.ashbyhq.com/posting-api/job-board/<slug>
  smartrecruiters  api.smartrecruiters.com/v1/companies/<slug>/postings (paged)
  workable         apply.workable.com/api/v1/widget/accounts/<slug>
  recruitee        <slug>.recruitee.com/api/offers/
  teamtailor       <slug>.teamtailor.com/jobs.rss (Teamtailor's documented public RSS)
  personio         <slug>.jobs.personio.de/xml (Personio's documented XML feed)
  workday          <tenant>.<wdN>.myworkdayjobs.com/wday/cxs/<tenant>/<site>/jobs
"""

import re
import xml.etree.ElementTree as ET

from . import http
from .model import days_ago_date, html_text, iso_date, posting, rfc822_date


def greenhouse(b: dict) -> list[dict]:
    data = http.get(f"https://boards-api.greenhouse.io/v1/boards/{b['slug']}/jobs").json()
    return [posting(b, j.get("title", ""), j.get("absolute_url", ""), (j.get("location") or {}).get("name", ""),
                    j.get("id", ""), iso_date(j.get("first_published") or j.get("updated_at")))
            for j in data.get("jobs", []) or []]


def lever(b: dict) -> list[dict]:
    data = http.get(f"https://api.lever.co/v0/postings/{b['slug']}?mode=json").json()
    rows = data if isinstance(data, list) else data.get("postings", [])
    return [posting(b, j.get("text", ""), j.get("hostedUrl") or j.get("applyUrl") or "",
                    (j.get("categories") or {}).get("location", ""), j.get("id", ""), iso_date(j.get("createdAt")))
            for j in rows]


def ashby(b: dict) -> list[dict]:
    data = http.get(f"https://api.ashbyhq.com/posting-api/job-board/{b['slug']}").json()
    out = []
    for j in data.get("jobs", []) or []:
        loc = j.get("location") or ((j.get("address") or {}).get("postalAddress") or {}).get("addressLocality", "")
        out.append(posting(b, j.get("title", ""), j.get("jobUrl") or j.get("applyUrl") or "", loc or "",
                           j.get("id", ""), iso_date(j.get("publishedAt"))))
    return out


SR_PAGE, SR_MAX_PAGES = 100, 10


def smartrecruiters(b: dict) -> list[dict]:
    out, seen = [], set()
    for page in range(SR_MAX_PAGES):
        data = http.get(f"https://api.smartrecruiters.com/v1/companies/{b['slug']}/postings",
                        params={"limit": SR_PAGE, "offset": page * SR_PAGE}).json()
        rows = data.get("content", []) or []
        for j in rows:
            pid = str(j.get("id", ""))
            if pid in seen:
                continue
            seen.add(pid)
            loc = j.get("location") or {}
            out.append(posting(b, j.get("name", ""),
                               j.get("applyUrl") or (f"https://jobs.smartrecruiters.com/{b['slug']}/{pid}" if pid else ""),
                               " ".join(str(loc.get(k) or "") for k in ("city", "region", "country")).strip(),
                               pid, iso_date(j.get("releasedDate"))))
        total = data.get("totalFound")
        if len(rows) < SR_PAGE or (isinstance(total, int) and len(seen) >= total):
            break
    return out


def workable(b: dict) -> list[dict]:
    data = http.get(f"https://apply.workable.com/api/v1/widget/accounts/{b['slug']}").json()
    merged: dict[str, dict] = {}
    for j in data.get("jobs") or []:
        key = j.get("shortcode") or j.get("url") or j.get("title", "")
        loc = ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x)
        m = merged.setdefault(key, dict(j, _locs=[]))
        if loc and loc not in m["_locs"]:
            m["_locs"].append(loc)
    out = []
    for j in merged.values():
        code = j.get("shortcode", "")
        loc = "; ".join(j["_locs"])
        if j.get("telecommuting") and "remote" not in loc.lower():
            loc = (loc + " (Remote)").strip()
        out.append(posting(b, j.get("title", ""),
                           f"https://apply.workable.com/{b['slug']}/j/{code}/" if code else j.get("url") or "",
                           loc, code, iso_date(j.get("published_on") or j.get("created_at"))))
    return out


def recruitee(b: dict) -> list[dict]:
    data = http.get(f"https://{b['slug']}.recruitee.com/api/offers/").json()
    return [posting(b, j.get("title", ""), j.get("careers_url") or j.get("url") or "",
                    " ".join(str(j.get(k) or "") for k in ("city", "country")).strip(), j.get("id", ""),
                    iso_date(j.get("published_at") or j.get("created_at")))
            for j in data.get("offers", []) or []]


def _xt(el, path: str, ns: dict | None = None) -> str:
    f = el.find(path, ns or {})
    return (f.text or "").strip() if f is not None and f.text else ""


_TT_ID = re.compile(r"/jobs/(\d+)")


def teamtailor(b: dict) -> list[dict]:
    ns = {"tt": "https://teamtailor.com/locations"}
    out, offset, per_page = [], 0, 100
    while True:
        r = http.get(f"https://{b['slug']}.teamtailor.com/jobs.rss", params={"offset": offset, "per_page": per_page})
        items = ET.fromstring(r.content).findall("./channel/item")
        for it in items:
            locs = [", ".join(x for x in (_xt(loc, "tt:city", ns), _xt(loc, "tt:country", ns)) if x)
                    for loc in it.findall("tt:locations/tt:location", ns)]
            locs = [x for x in locs if x] or (["Remote"] if _xt(it, "remoteStatus") == "fully" else [])
            link = _xt(it, "link")
            m = _TT_ID.search(link)
            out.append(posting(b, _xt(it, "title"), link, "; ".join(locs), m.group(1) if m else "",
                               rfc822_date(_xt(it, "pubDate"))))
        if len(items) < per_page or offset >= 900:
            return out
        offset += per_page


def personio(b: dict) -> list[dict]:
    host = b["slug"] if "." in b["slug"] else f"{b['slug']}.jobs.personio.de"
    r = http.get(f"https://{host}/xml", params={"language": "en"})
    out = []
    for pos in ET.fromstring(r.content).findall("./position"):
        pid = _xt(pos, "id")
        offices = [_xt(pos, "office")] + [(o.text or "").strip() for o in pos.findall("additionalOffices/office")]
        out.append(posting(b, _xt(pos, "name"), _xt(pos, "applyUrl") or f"https://{host}/job/{pid}",
                           "; ".join(o for o in offices if o), pid, iso_date(_xt(pos, "createdAt"))))
    return out


# Workday: newest postings first, searched for engineering titles; stops once a
# page holds nothing posted in the window. A full listing of a large Workday
# board is hundreds of pages, so the dataset carries Workday's recent window only.
WD_PAGES, WD_PAGE_SIZE, WD_SEARCH, WD_WINDOW_DAYS = 2, 20, "engineer", 7
_WD_REQ = re.compile(r"_([A-Z]{1,4}-?\d[\w-]*?)(?:-\d+)?/?$")


def wd_days_ago(text: str) -> int | None:
    """'Posted Today' -> 0, 'Posted Yesterday' -> 1, 'Posted 3 Days Ago' -> 3, '30+ Days Ago' -> 31."""
    t = (text or "").lower()
    if not t:
        return None
    if "today" in t:
        return 0
    if "yesterday" in t:
        return 1
    m = re.search(r"\d+", t)
    return int(m.group(0)) + (1 if "+" in t else 0) if m else None


def _days_or_old(d):
    """A missing date counts as old (99 days); 0 ("Posted Today") stays 0."""
    return 99 if d is None else d


def workday(b: dict, pace=None) -> list[dict]:
    """Newest postings matching searchText "engineer", up to WD_PAGES pages; stops
    early on a short page or a page older than WD_WINDOW_DAYS. `pace` (a
    wdjob.ClusterPace) spaces the requests and sees every answer's status."""
    host, tenant, site = b["wd_host"], b["wd_tenant"], b["wd_site"]
    endpoint = f"https://{host}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
    out = []
    for page in range(WD_PAGES):
        body = {"appliedFacets": {}, "limit": WD_PAGE_SIZE, "offset": page * WD_PAGE_SIZE, "searchText": WD_SEARCH}
        if pace is None:
            data = http.post_json(endpoint, body).json()
        else:
            pace.wait()
            try:
                resp = http.post_json(endpoint, body)
            except Exception as e:
                pace.answer(getattr(getattr(e, "response", None), "status_code", None))
                raise
            pace.answer(resp.status_code)
            data = resp.json()
        rows = data.get("jobPostings") or []
        for j in rows:
            ext = j.get("externalPath") or ""
            days = wd_days_ago(j.get("postedOn"))
            m = _WD_REQ.search(ext)
            out.append(posting(b, j.get("title", ""), f"https://{host}.myworkdayjobs.com/{site}{ext}" if ext else "",
                               j.get("locationsText", ""), m.group(1) if m else ext, days_ago_date(days),
                               posted_at_approx=True))
        if len(rows) < WD_PAGE_SIZE or all(_days_or_old(wd_days_ago(j.get("postedOn"))) > WD_WINDOW_DAYS for j in rows):
            break
    return out


POLLERS = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby, "smartrecruiters": smartrecruiters,
           "workable": workable, "recruitee": recruitee, "teamtailor": teamtailor, "personio": personio,
           "workday": workday}
