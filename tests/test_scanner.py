import gzip
import json
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import requests

from jobscanner import boards, cli, pollers, pool, state, titles
from jobscanner.model import board_key, posting

ROOT = Path(__file__).resolve().parent.parent


def http_error(code, retry_after=None):
    r = requests.Response()
    r.status_code = code
    if retry_after is not None:
        r.headers["Retry-After"] = str(retry_after)
    return requests.HTTPError(str(code), response=r)


class Resp:
    def __init__(self, data=None, content=""):
        self._data, self.content = data, content.encode("utf-8")

    def json(self):
        return self._data


class TitleTests(unittest.TestCase):
    def test_keeps_entry_level_and_plain_software_titles(self):
        self.assertEqual(titles.match_kind("Software Engineer, New Grad 2027"), "strong")
        self.assertEqual(titles.match_kind("2027 Technology Graduate Programme"), "strong")
        self.assertEqual(titles.match_kind("Associate Software Engineer"), "strong")
        self.assertEqual(titles.match_kind("Backend Engineer"), "generic")
        self.assertEqual(titles.match_kind("Junior/Mid-Level Software Engineer"), "generic")

    def test_drops_senior_part_time_and_non_software(self):
        for t in ("Senior Software Engineer", "Staff Engineer", "Software Engineer II", "Software Engineering Intern",
                  "Werkstudent Softwareentwicklung", "Mechanical Engineer I", "Sales Engineer",
                  "Engineering Manager", "Account Executive", "", "Software Engineer_Summer 2027"):
            self.assertIsNone(titles.match_kind(t), t)

    def test_member_of_technical_staff_is_not_staff(self):
        self.assertEqual(titles.match_kind("Member of Technical Staff, New Grad"), "strong")


class PollerTests(unittest.TestCase):
    B = {"company": "Acme", "ats": "greenhouse", "slug": "acme"}

    def test_greenhouse(self):
        data = {"jobs": [{"id": 77, "title": "Software Engineer", "absolute_url": "https://x/77",
                          "location": {"name": "NYC"}, "first_published": "2026-12-01T10:00:00Z"}]}
        with mock.patch.object(pollers.http, "get", return_value=Resp(data)) as g:
            [p] = pollers.greenhouse(self.B)
        self.assertIn("boards-api.greenhouse.io/v1/boards/acme/jobs", g.call_args[0][0])
        self.assertEqual((p["id"], p["board"], p["ats_job_id"], p["posted_at"], p["location"]),
                         ("greenhouse:77", "greenhouse:acme", "77", "2026-12-01", "NYC"))

    def test_smartrecruiters_pages_until_total(self):
        page = lambda n, start: {"content": [{"id": str(start + i), "name": "SWE", "location": {"city": "Berlin"}}
                                             for i in range(n)], "totalFound": 150}
        b = {"company": "Acme", "ats": "smartrecruiters", "slug": "Acme"}
        with mock.patch.object(pollers.http, "get", side_effect=[Resp(page(100, 0)), Resp(page(50, 100))]) as g:
            out = pollers.smartrecruiters(b)
        self.assertEqual((len(out), g.call_count), (150, 2))

    def test_teamtailor_rss(self):
        rss = """<?xml version="1.0"?><rss xmlns:tt="https://teamtailor.com/locations"><channel><item>
<title>Graduate Software Engineer</title><pubDate>Tue, 01 Dec 2026 11:09:13 +0000</pubDate>
<link>https://acme.teamtailor.com/jobs/6021-grad-swe</link><tt:locations><tt:location><tt:city>London</tt:city>
<tt:country>United Kingdom</tt:country></tt:location></tt:locations></item></channel></rss>"""
        with mock.patch.object(pollers.http, "get", return_value=Resp(content=rss)):
            [p] = pollers.teamtailor({"company": "Acme", "ats": "teamtailor", "slug": "acme"})
        self.assertEqual((p["ats_job_id"], p["location"], p["posted_at"]), ("6021", "London, United Kingdom",
                                                                              "2026-12-01"))

    def test_personio_xml(self):
        xml = """<?xml version="1.0" encoding="UTF-8"?><workzag-jobs><position><id>7</id><office>Berlin</office>
<additionalOffices><office>München</office></additionalOffices><name>Junior Backend Engineer (m/w/d)</name>
<createdAt>2026-12-01T10:00:00+00:00</createdAt></position></workzag-jobs>"""
        with mock.patch.object(pollers.http, "get", return_value=Resp(content=xml)):
            [p] = pollers.personio({"company": "Acme", "ats": "personio", "slug": "acme"})
        self.assertEqual((p["url"], p["location"]), ("https://acme.jobs.personio.de/job/7", "Berlin; München"))

    def test_workday_dates_are_approximate_and_req_id_parsed(self):
        data = {"jobPostings": [{"title": "Software Engineer I", "externalPath": "/job/Austin-TX/SWE-I_R0012448",
                                 "locationsText": "Austin, TX", "postedOn": "Posted 3 Days Ago"}]}
        b = {"company": "Acme", "ats": "workday", "wd_host": "acme.wd5", "wd_tenant": "acme", "wd_site": "External"}
        with mock.patch.object(pollers.http, "post_json", return_value=Resp(data)) as p:
            [row] = pollers.workday(b)
        self.assertIn("acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/jobs", p.call_args[0][0])
        self.assertEqual((row["ats_job_id"], row["posted_at_approx"], row["board"]),
                         ("R0012448", True, "workday:acme.wd5:external"))
        self.assertEqual(p.call_count, 1)  # nothing older than the window: one page is enough
        self.assertEqual((pollers.wd_days_ago("Posted 30+ Days Ago"), pollers.wd_days_ago("Posted Today")), (31, 0))

    def test_errors_propagate(self):
        with mock.patch.object(pollers.http, "get", side_effect=http_error(404)):
            with self.assertRaises(requests.HTTPError):
                pollers.lever({"company": "A", "ats": "lever", "slug": "a"})


class PoolTests(unittest.TestCase):
    def test_family_limits(self):
        active, peak, lock = {}, {}, threading.Lock()

        def job(fam):
            def fn():
                with lock:
                    active[fam] = active.get(fam, 0) + 1
                    peak[fam] = max(peak.get(fam, 0), active[fam])
                time.sleep(0.02)
                with lock:
                    active[fam] -= 1
                return []
            return fn
        fams = ["greenhouse.io", "myworkdayjobs.com"]
        pool.run_polls([(i, fams[i % 2], job(fams[i % 2])) for i in range(30)])
        self.assertLessEqual(peak["greenhouse.io"], 4)
        self.assertEqual(peak["myworkdayjobs.com"], 1)

    def test_429_retried_once_then_failed(self):
        gate = pool.HostGate(clock=lambda: 0.0)
        gate.sleep = lambda s: gate.until.clear()
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise http_error(429, 3)
            return ["x"]

        def always():
            raise http_error(429)
        r1, r2 = pool.run_polls([("a", "lever.co", flaky), ("b", "ashbyhq.com", always)], gate=gate)
        self.assertEqual((r1["ok"], r1["throttled"]), (True, 1))
        self.assertEqual((r2["ok"], r2["throttled"], r2["status"]), (False, 2, 429))

    def test_404_not_retried(self):
        n = {"c": 0}

        def gone():
            n["c"] += 1
            raise http_error(404)
        [r] = pool.run_polls([("a", "lever.co", gone)])
        self.assertEqual((r["ok"], r["status"], n["c"]), (False, 404, 1))


class StateTests(unittest.TestCase):
    def test_failed_polls_never_count_as_empty_and_404s_retire(self):
        st = {}
        for _ in range(5):
            state.record(st, "k", True, 0, 200, "t")
        state.record(st, "k", False, None, 429, "t")
        state.record(st, "k", False, None, 503, "t")
        self.assertEqual((st["k"]["empty"], st["k"]["flagged_empty"]), (5, False))
        state.record(st, "k", True, 0, 200, "t")
        self.assertTrue(st["k"]["flagged_empty"])
        state.record(st, "k", True, 3, 200, "t")
        self.assertEqual((st["k"]["empty"], st["k"]["flagged_empty"]), (0, False))
        for _ in range(3):
            state.record(st, "k", False, None, 404, "t")
        self.assertFalse(state.retired(st, "k"))
        state.record(st, "k", False, None, 410, "t")
        self.assertTrue(state.retired(st, "k"))

    def test_a_good_poll_resets_the_404_streak(self):
        st = {}
        for code in (404, 404, 404):
            state.record(st, "k", False, None, code, "t")
        state.record(st, "k", True, 2, 200, "t")
        state.record(st, "k", False, None, 404, "t")
        self.assertEqual(st["k"]["gone"], 1)


class BoardTests(unittest.TestCase):
    def test_registry_rows(self):
        self.assertIsNone(boards.registry_board({"ats": "greenhouse", "region": "eu", "board": "x"}))
        self.assertIsNone(boards.registry_board({"ats": "join", "board": "x"}))
        self.assertIsNone(boards.registry_board({"ats": "lever", "board": "x", "retired": True}))
        wd = boards.registry_board({"ats": "workday", "board": "nvidia/wd5/Ext", "name": "NVIDIA"})
        self.assertEqual(board_key(wd), "workday:nvidia.wd5:ext")
        pe = boards.registry_board({"ats": "personio", "board": "acme", "region": "com"})
        self.assertEqual(pe["slug"], "acme.jobs.personio.com")
        self.assertEqual(pe["source"], "career-ops registry")

    def test_plain_board_keeps_pointer_fields_only(self):
        b = boards.plain_board({"company": "A", "ats_type": "ashby", "ats_slug": "a", "tier": 1, "hits": 4,
                                "first_seen": "x", "notes": "y"}, "discovered")
        self.assertEqual(b, {"company": "A", "ats": "ashby", "slug": "a", "source": "discovered"})

    def test_shards_are_stable_and_cover_everything(self):
        keys = [f"greenhouse:b{i}" for i in range(500)]
        shards = [boards.shard_of(k, 16) for k in keys]
        self.assertEqual(shards, [boards.shard_of(k, 16) for k in keys])
        self.assertEqual(set(shards), set(range(16)))


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.ga = {"company": "A", "ats": "greenhouse", "slug": "a"}
        self.gb = {"company": "B", "ats": "greenhouse", "slug": "b"}

    def shard(self, i, postings, report):
        with open(os.path.join(self.d, f"postings-{i}.jsonl"), "w", encoding="utf-8") as f:
            f.write("".join(json.dumps(p) + "\n" for p in postings))
        with open(os.path.join(self.d, f"report-{i}.json"), "w", encoding="utf-8") as f:
            json.dump(report, f)

    def test_first_seen_carried_and_failed_boards_keep_postings(self):
        p1 = dict(posting(self.ga, "Software Engineer", "https://a/1", job_id="1"), match="generic")
        old_a = dict(p1, first_seen="2026-12-01T00:00:00Z", last_seen="2026-12-06T00:00:00Z")
        old_b = dict(posting(self.gb, "Backend Engineer", "https://b/9", job_id="9"), match="generic",
                     first_seen="2026-12-02T00:00:00Z", last_seen="2026-12-06T00:00:00Z")
        stale = dict(old_b, id="greenhouse:8", last_seen="2026-11-01T00:00:00Z")
        self.shard(0, [p1], [{"board": "greenhouse:a", "ats": "greenhouse", "ok": True, "status": 200, "jobs": 3,
                              "seconds": 1.0, "throttled": 0},
                             {"board": "greenhouse:b", "ats": "greenhouse", "ok": False, "status": 429,
                              "seconds": 2.0, "throttled": 2}])
        out, man, st = cli.merge(self.d, 2, [self.ga, self.gb], [old_a, old_b, stale], {}, "2026-12-07T00:00:00Z")
        by = {p["id"]: p for p in out}
        self.assertEqual(by["greenhouse:1"]["first_seen"], "2026-12-01T00:00:00Z")
        self.assertEqual(by["greenhouse:1"]["last_seen"], "2026-12-07T00:00:00Z")
        self.assertIn("greenhouse:9", by)          # board b failed: carried over
        self.assertNotIn("greenhouse:8", by)       # but not past CARRY_DAYS
        self.assertEqual(man["shards"]["missing"], [1])
        self.assertEqual((man["postings"]["carried_over"], man["by_ats"]["greenhouse"]["failed_429"]), (1, 1))
        self.assertNotIn("empty", st["greenhouse:b"])  # a throttled poll never counts as empty

    def test_cli_roundtrip(self):
        bd = os.path.join(self.d, "boards")
        os.makedirs(bd)
        boards.write(os.path.join(bd, "x.ndjson"), [self.ga])
        jobs = [posting(self.ga, "Software Engineer, New Grad", "https://a/2", job_id="2"),
                posting(self.ga, "Senior Software Engineer", "https://a/3", job_id="3")]
        out = os.path.join(self.d, "out")
        with mock.patch.dict(cli.POLLERS, {"greenhouse": lambda b: jobs}):
            cli.main(["poll", "--shard", "0", "--shards", "1", "--boards", bd, "--out", out])
        pub = os.path.join(self.d, "pub")
        cli.main(["merge", "--shards", "1", "--in", out, "--boards", bd, "--publish", pub])
        with gzip.open(os.path.join(pub, "postings.jsonl.gz"), "rt", encoding="utf-8") as f:
            rows = [json.loads(x) for x in f]
        self.assertEqual([r["ats_job_id"] for r in rows], ["2"])
        self.assertEqual(rows[0]["match"], "strong")
        for k in ("board", "ats", "company", "title", "location", "url", "ats_job_id", "posted_at", "first_seen"):
            self.assertIn(k, rows[0])
        with open(os.path.join(pub, "manifest.json"), encoding="utf-8") as f:
            man = json.load(f)
        self.assertEqual((man["schema"], man["boards"]["ok"]), (1, 1))


class HygieneTests(unittest.TestCase):
    """Nothing personal or secret in the tracked text files."""
    EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
    SHEET = re.compile(r"docs\.google\.com/spreadsheets|[A-Za-z0-9_-]{40,}")
    TOKEN = re.compile(r"\b(?:ghp|gho|ghs|github_pat)_[A-Za-z0-9_]{20,}")

    def files(self):
        for p in ROOT.rglob("*"):
            if p.is_file() and ".git" not in p.parts and p.suffix in {".py", ".md", ".json", ".yml", ".toml", ".txt",
                                                                        ".cfg"} and "boards" not in p.parts:
                yield p

    def test_no_emails_tokens_or_sheet_ids(self):
        for p in self.files():
            text = p.read_text(encoding="utf-8")
            for m in self.EMAIL.finditer(text):
                self.assertTrue(m.group(0).endswith(("users.noreply.github.com", ".invalid")),
                                f"{p}: {m.group(0)}")
            self.assertIsNone(self.TOKEN.search(text), p)
            self.assertIsNone(re.search(r"docs\.google\.com/spreadsheets", text), p)


if __name__ == "__main__":
    unittest.main()
