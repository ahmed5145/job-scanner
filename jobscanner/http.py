"""One shared HTTP session with a User-Agent that names the project and its repo."""

import os
import threading

import requests

from . import __version__

# Set SCANNER_REPO_URL in the workflow to the public repository's URL.
REPO_URL = os.environ.get("SCANNER_REPO_URL", "https://github.com/ahmed5145/job-scanner")
USER_AGENT = f"job-scanner/{__version__} (+{REPO_URL}; open dataset of entry-level software job postings)"
TIMEOUT = 25

_local = threading.local()


def session() -> requests.Session:
    """A per-thread session (requests.Session is not thread-safe)."""
    s = getattr(_local, "s", None)
    if s is None:
        s = _local.s = requests.Session()
        s.headers.update({"User-Agent": USER_AGENT})
    return s


def get(url: str, **kw) -> requests.Response:
    """GET that raises on any non-2xx, so a failed poll can never look empty."""
    r = session().get(url, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r


def post_json(url: str, body: dict) -> requests.Response:
    r = session().post(url, json=body, timeout=TIMEOUT,
                       headers={"Content-Type": "application/json", "Accept": "application/json"})
    r.raise_for_status()
    return r
