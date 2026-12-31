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

from jobscanner import boards, cli, pollers, pool, state, titles, paced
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

    def test_support_engineer_titles_are_their_own_kind(self):
        for t in ("Support Engineer", "Technical Support Engineer - US", "Developer Support Engineer",
                  "Associate Support Engineer", "Technical Support Associate", "Product Support Technician",
                  "Support Engineer I (Weekend Shift)"):
            self.assertEqual(titles.match_kind(t), "support", t)

    def test_support_titles_that_stay_out(self):
        for t in ("Senior Support Engineer", "Support Engineer II", "Technical Support Engineer 3",
                  "Technical Support Manager", "Support Engineer Intern", "Field Support Engineer",
                  "Hardware Support Engineer", "IT Support Engineer", "Desktop Support Technician",
                  "Help Desk Technical Support", "Technical Support Engineer (Night Shift)",
                  "Technical Support - Call Center", "Support Associate", "Customer Support Representative"):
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

    def test_workday_page_posted_today_reads_the_next_page(self):
        rows = [{"title": f"Software Engineer {i}", "externalPath": f"/job/x/SE_R{i}", "postedOn": "Posted Today"}
                for i in range(20)]
        b = {"company": "Acme", "ats": "workday", "wd_host": "acme.wd12", "wd_tenant": "acme", "wd_site": "Ext"}
        with mock.patch.object(pollers.http, "post_json",
                               side_effect=[Resp({"jobPostings": rows}), Resp({"jobPostings": rows[:2]})]) as p:
            pollers.workday(b)
        self.assertEqual(p.call_count, 2)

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
        self.assertLessEqual(peak["greenhouse.io"], pool.PER_HOST_OVERRIDES["greenhouse.io"])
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

    def test_workday_one_request_per_tenant_host_under_a_higher_family_cap(self):
        lock, active, peak = threading.Lock(), {}, {}

        def job(host):
            def fn():
                with lock:
                    active[host] = active.get(host, 0) + 1
                    peak[host] = max(peak.get(host, 0), active[host])
                    active["*"] = active.get("*", 0) + 1
                    peak["*"] = max(peak.get("*", 0), active["*"])
                time.sleep(0.02)
                with lock:
                    active[host] -= 1
                    active["*"] -= 1
                return []
            return fn
        gate = pool.HostGate(overrides={"myworkdayjobs.com": 6})
        hosts = [f"t{i % 3}.wd5.myworkdayjobs.com" for i in range(24)]
        pool.run_polls([(i, "myworkdayjobs.com", job(h), h) for i, h in enumerate(hosts)], gate=gate)
        self.assertTrue(all(peak[h] == 1 for h in set(hosts)), peak)
        self.assertLessEqual(peak["*"], 3)  # 3 tenants, one request each

    def test_breaker_opens_after_a_run_of_throttled_polls_and_skips_the_rest(self):
        gate = pool.HostGate(clock=lambda: 0.0, breaker_after=3, breaker_probe=300)
        gate.sleep = lambda s: gate.until.clear()
        n = {"c": 0}

        def throttled():
            n["c"] += 1
            raise http_error(429)
        rs = pool.run_polls([(i, "myworkdayjobs.com", throttled, f"t{i}.wd1.myworkdayjobs.com")
                             for i in range(10)], global_cap=1, gate=gate)
        self.assertEqual(n["c"], 6)  # 3 polls x 2 attempts, then no more requests
        self.assertEqual([r["skipped"] for r in rs], [False] * 3 + [True] * 7)
        self.assertTrue(all(r["status"] == 429 and not r["ok"] for r in rs))

    def test_breaker_probe_closes_it_on_success(self):
        now = {"t": 0.0}
        gate = pool.HostGate(clock=lambda: now["t"], breaker_after=1, breaker_probe=300)
        gate.sleep = lambda s: gate.until.clear()

        def throttled():
            raise http_error(429)
        pool.run_polls([("a", "myworkdayjobs.com", throttled)], gate=gate)
        self.assertTrue(gate.breaker_open("myworkdayjobs.com"))
        [skip] = pool.run_polls([("b", "myworkdayjobs.com", lambda: ["x"])], gate=gate)
        self.assertTrue(skip["skipped"])
        now["t"] = 301.0
        [probe, after] = pool.run_polls([("c", "myworkdayjobs.com", lambda: ["x"]),
                                         ("d", "myworkdayjobs.com", lambda: ["y"])], global_cap=1, gate=gate)
        self.assertTrue(probe["ok"] and after["ok"])
        self.assertFalse(gate.breaker_open("myworkdayjobs.com"))

    def test_seconds_is_request_time_and_queueing_is_separate(self):
        def slow():
            time.sleep(0.05)
            return []
        gate = pool.HostGate(overrides={"myworkdayjobs.com": 1})
        rs = pool.run_polls([(i, "myworkdayjobs.com", slow) for i in range(3)], global_cap=3, gate=gate)
        self.assertTrue(all(0.04 <= r["seconds"] < 0.09 for r in rs), rs)
        self.assertGreaterEqual(max(r["waited"] for r in rs), 0.08)  # the last one queued behind two

    def test_breaker_is_per_family(self):
        gate = pool.HostGate(clock=lambda: 0.0, breaker_after=1)
        gate.sleep = lambda s: gate.until.clear()

        def throttled():
            raise http_error(429)
        rs = pool.run_polls([("a", "myworkdayjobs.com", throttled), ("b", "lever.co", lambda: ["x"])],
                            global_cap=1, gate=gate)
        self.assertTrue(rs[1]["ok"])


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

    def test_a_skipped_poll_does_not_count_as_polled(self):
        st = {}
        state.record(st, "k", False, None, 429, "t", skipped=True)
        self.assertEqual(st["k"], {"last_skipped": "t"})
        state.record(st, "k", False, None, 429, "t2")
        self.assertEqual(st["k"]["last_polled"], "t2")

    def test_a_good_poll_resets_the_404_streak(self):
        st = {}
        for code in (404, 404, 404):
            state.record(st, "k", False, None, code, "t")
        state.record(st, "k", True, 2, 200, "t")
        state.record(st, "k", False, None, 404, "t")
        self.assertEqual(st["k"]["gone"], 1)


class ShardTests(unittest.TestCase):
    def test_poll_shard_polls_every_live_board_but_the_paced_ones(self):
        gk = {"company": "G", "ats": "greenhouse", "slug": "g"}
        wd = {"company": "W", "ats": "workday", "wd_host": "w.wd5", "wd_tenant": "w", "wd_site": "Ext"}
        gone = {"company": "X", "ats": "lever", "slug": "x"}
        rc = {"company": "R", "ats": "recruitee", "slug": "r"}
        pe = {"company": "P", "ats": "personio", "slug": "p"}
        st = {board_key(gone): {"retired": "HTTP 404"}}
        seen = []

        def fake_run(tasks):
            seen.extend(tasks)
            return [{"key": t[0], "family": t[1], "ok": True, "value": [], "status": 200, "seconds": 0.1,
                     "throttled": 0} for t in tasks]
        _, report = cli.poll_shard([gk, wd, gone, rc, pe], st, 0, 1, run_polls_fn=fake_run)
        self.assertEqual({r["board"] for r in report}, {board_key(gk)})  # the paced job takes the others


class FakeClock:
    def __init__(self):
        self.t, self.slept = 1000.0, []

    def __call__(self):
        return self.t

    def sleep(self, d):
        self.slept.append(round(d, 3))
        self.t += d


def wd(name, cluster):
    return {"company": name, "ats": "workday", "wd_host": f"{name}.{cluster}", "wd_tenant": name, "wd_site": "Ext"}


class WorkdayJobTests(unittest.TestCase):
    def test_blocked_clusters_on_actions_only_with_override(self):
        self.assertEqual(paced.blocked_clusters({"GITHUB_ACTIONS": "true"}), {"wd1", "wd3", "wd5", "wd103"})
        self.assertEqual(paced.blocked_clusters({}), frozenset())
        self.assertEqual(paced.blocked_clusters({"GITHUB_ACTIONS": "true", "SCANNER_WORKDAY_SKIP": "none"}),
                         frozenset())
        self.assertEqual(paced.blocked_clusters({"SCANNER_WORKDAY_SKIP": "wd5, wd1"}), {"wd1", "wd5"})

    def test_blocked_boards_never_called_and_reported_apart(self):
        called = []

        def poll(b, pace):
            pace.wait()
            called.append(b["wd_host"])
            pace.answer(200)
            return [posting(b, "Software Engineer", "https://x/" + b["company"], job_id=b["company"])]
        bs = [wd("a", "wd5"), wd("b", "wd12"), wd("c", "wd1"), wd("d", "wd103"), wd("e", "wd108"), wd("f", "wd3"),
              {"company": "G", "ats": "greenhouse", "slug": "g"}, wd("r", "wd12")]
        st = {board_key(bs[-1]): {"retired": "HTTP 404"}}
        found, report = paced.poll_paced(bs, st, blocked=paced.BLOCKED_ON_ACTIONS, poll=poll,
                                         pace_factory=lambda g: paced.ClusterPace(clock=FakeClock(), sleep=lambda d: None))
        self.assertEqual(sorted(called), ["b.wd12", "e.wd108"])
        needs = {r["board"]: r["cluster"] for r in report if r.get("needs_other_ip")}
        self.assertEqual(sorted(needs.values()), ["wd1", "wd103", "wd3", "wd5"])
        self.assertTrue(all(not r["ok"] and r["status"] is None for r in report if r.get("needs_other_ip")))
        self.assertEqual(len(found), 2)

    def test_pace_spaces_a_cluster_backs_off_and_stops(self):
        clock = FakeClock()
        pace = paced.ClusterPace(gap=12, clock=clock, sleep=clock.sleep)
        pace.wait(); pace.answer(200)
        pace.wait(); pace.answer(429)                    # 12 s after the first; gap -> 24
        pace.wait(); pace.answer(200)                    # waited 24, then reset
        pace.wait()
        self.assertEqual(clock.slept, [12.0, 24.0, 12.0])
        pace.answer(200)
        for _ in range(6):
            pace.wait(); pace.answer(429)
        self.assertTrue(pace.stopped)
        self.assertLessEqual(max(clock.slept), paced.BACKOFF_MAX)
        with self.assertRaises(paced.ClusterStopped):
            pace.wait()

    def test_stopped_cluster_skips_the_rest_without_calling(self):
        calls = []

        def poll(b, pace):
            calls.append(b["company"])
            pace.wait()
            pace.answer(429)
            raise http_error(429)
        clock = FakeClock()
        pace = paced.ClusterPace(clock=clock, sleep=clock.sleep, stop_after=2)
        _, report = paced.poll_cluster([wd(x, "wd12") for x in "abcd"], pace, poll)
        self.assertEqual(calls, ["a", "b"])               # c and d: cluster stopped, never called
        self.assertEqual([r["skipped"] for r in report], [False, False, True, True])
        self.assertEqual([r["status"] for r in report], [429, 429, 429, 429])
        self.assertEqual([r["throttled"] for r in report], [1, 1, 0, 0])

    def test_poller_uses_search_text_and_reports_status_to_pace(self):
        class R:
            status_code = 200

            def json(self):
                return {"jobPostings": [{"title": "Software Engineer", "externalPath": "/job/x_R1",
                                         "postedOn": "Posted Today", "locationsText": "NYC"}]}
        clock = FakeClock()
        pace = paced.ClusterPace(clock=clock, sleep=clock.sleep)
        with mock.patch.object(pollers.http, "post_json", return_value=R()) as pj:
            jobs = pollers.workday(wd("a", "wd12"), pace)
        self.assertEqual(pj.call_args.args[1]["searchText"], "engineer")
        self.assertEqual((len(jobs), pace.requests), (1, 1))
        with mock.patch.object(pollers.http, "post_json", side_effect=http_error(429)):
            with self.assertRaises(requests.HTTPError):
                pollers.workday(wd("a", "wd12"), pace)
        self.assertEqual((pace.throttled, pace.gap), (1, 24))


class PacedFamiliesTests(unittest.TestCase):
    def test_recruitee_and_personio_one_group_each_one_at_a_time_with_gap(self):
        clocks, order = {}, []

        def factory(g):
            c = clocks[g] = FakeClock()
            return paced.ClusterPace(gap=paced.GAPS[g.split(":")[0]], clock=c, sleep=c.sleep)

        def fake(ats):
            def poll(b):
                order.append(b["slug"])
                return []
            return poll
        bs = [{"company": f"R{i}", "ats": "recruitee", "slug": f"r{i}"} for i in range(3)]
        bs += [{"company": f"P{i}", "ats": "personio", "slug": f"p{i}"} for i in range(2)]
        bs += [{"company": "G", "ats": "greenhouse", "slug": "g"}]
        with mock.patch.dict(pollers.POLLERS, {"recruitee": fake("recruitee"), "personio": fake("personio")}):
            _, report = paced.poll_paced(bs, {}, blocked=frozenset(), pace_factory=factory)
        self.assertEqual(sorted(clocks), ["personio", "recruitee"])
        self.assertEqual(clocks["recruitee"].slept, [2.0, 2.0])   # one at a time, 2 s apart
        self.assertEqual(clocks["personio"].slept, [1.0])
        self.assertEqual(len(report), 5)                           # greenhouse stays in the shards
        self.assertEqual({r["group"] for r in report}, {"recruitee", "personio"})

    def test_recruitee_429_backs_off_then_stops_the_family(self):
        clock = FakeClock()
        pace = paced.ClusterPace(gap=2, clock=clock, sleep=clock.sleep, stop_after=3)
        calls = []

        def boom(b):
            calls.append(b["slug"])
            raise http_error(429)
        bs = [{"company": f"R{i}", "ats": "recruitee", "slug": f"r{i}"} for i in range(5)]
        _, report = paced.poll_cluster(bs, pace, paced.one_request(boom))
        self.assertEqual(calls, ["r0", "r1", "r2"])
        self.assertEqual(clock.slept, [4.0, 8.0])                  # 2 s doubled after each 429
        self.assertEqual([r["skipped"] for r in report], [False, False, False, True, True])
        self.assertEqual([r["status"] for r in report], [429] * 5)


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
        self.assertEqual(st["greenhouse:a"]["last_polled"], "2026-12-07T00:00:00Z")

    def test_paced_job_merged_and_needs_ip_counted_apart(self):
        wa, wb = wd("a", "wd12"), wd("b", "wd5")
        p = dict(posting(wa, "Software Engineer", "https://a/1", job_id="1"), match="generic")
        with open(os.path.join(self.d, "postings-paced.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps(p) + "\n")
        with open(os.path.join(self.d, "report-paced.json"), "w", encoding="utf-8") as f:
            json.dump([{"board": board_key(wa), "ats": "workday", "cluster": "wd12", "ok": True, "status": 200,
                        "jobs": 1, "seconds": 1.0, "throttled": 0, "skipped": False},
                       {"board": board_key(wb), "ats": "workday", "cluster": "wd5", "ok": False, "status": None,
                        "seconds": 0.0, "throttled": 0, "skipped": False, "needs_other_ip": True}], f)
        self.shard(0, [], [])
        st = {board_key(wb): {"last_polled": "2026-12-01T00:00:00Z", "empty": 2}}
        out, man, st = cli.merge(self.d, 1, [wa, wb], [], st, "2026-12-07T00:00:00Z")
        self.assertEqual([x["id"] for x in out], [p["id"]])
        self.assertEqual(man["paced_job"]["reported"], True)
        self.assertEqual(man["shards"], {"expected": 1, "reported": 1, "missing": []})
        self.assertEqual((man["boards"]["polled"], man["boards"]["ok"], man["boards"]["failed"]), (1, 1, 0))
        self.assertEqual(man["boards"]["needs_other_ip"], {"total": 1, "by_cluster": {"wd5": 1}})
        self.assertEqual(man["by_ats"]["workday"]["needs_other_ip"], 1)
        self.assertNotIn("failed", man["by_ats"]["workday"])
        self.assertEqual(st[board_key(wb)], {"last_polled": "2026-12-01T00:00:00Z", "empty": 2,
                                              "needs_other_ip": "wd5"})  # nothing else touched
        self.assertEqual(cli.board_health([wa, wb], st)["needs_other_ip"], {"wd5": [board_key(wb)]})
        state.record(st, board_key(wb), True, 3, 200, "2026-12-08T00:00:00Z")  # polled later (another IP)
        self.assertNotIn("needs_other_ip", st[board_key(wb)])

    def test_missing_paced_job_is_reported(self):
        self.shard(0, [], [])
        _, man, _ = cli.merge(self.d, 1, [self.ga], [], {}, "2026-12-07T00:00:00Z")
        self.assertEqual(man["paced_job"]["reported"], False)

    def test_one_job_per_paced_group_merged_and_missing_groups_listed(self):
        w12, w5, w8 = wd("a", "wd12"), wd("b", "wd5"), wd("c", "wd8")
        rec = {"company": "R", "ats": "recruitee", "slug": "r"}
        groups, needs = paced.plan([w12, w5, w8, rec, self.ga], {}, frozenset({"wd5"}))
        self.assertEqual(list(groups), ["recruitee", "workday-wd12", "workday-wd8"])
        self.assertEqual([n["board"] for n in needs], [board_key(w5)])
        p = dict(posting(w12, "Software Engineer", "https://a/1", job_id="1"), match="generic")
        files = {"paced-workday-wd12": ([p], [{"board": board_key(w12), "ats": "workday", "cluster": "wd12",
                                               "ok": True, "status": 200, "jobs": 1, "seconds": 1.0,
                                               "throttled": 0, "skipped": False}]),
                 "paced-recruitee": ([], [{"board": board_key(rec), "ats": "recruitee", "ok": True,
                                           "status": 200, "jobs": 0, "seconds": 1.0, "throttled": 0,
                                           "skipped": False}]),
                 "paced-blocked": ([], needs)}
        for tag, (posts, rep) in files.items():
            with open(os.path.join(self.d, f"postings-{tag}.jsonl"), "w", encoding="utf-8") as f:
                f.writelines(json.dumps(x) + "\n" for x in posts)
            with open(os.path.join(self.d, f"report-{tag}.json"), "w", encoding="utf-8") as f:
                json.dump(rep, f)
        self.shard(0, [], [])
        out, man, _ = cli.merge(self.d, 1, [w12, w5, w8, rec, self.ga], [], {}, "2026-12-07T00:00:00Z",
                                blocked=frozenset({"wd5"}))
        self.assertEqual([x["id"] for x in out], [p["id"]])
        self.assertEqual(man["paced_job"]["groups_reported"], ["recruitee", "workday-wd12"])
        self.assertEqual(man["paced_job"]["groups_missing"], ["workday-wd8"])   # its job never reported
        self.assertEqual(man["boards"]["needs_other_ip"], {"total": 1, "by_cluster": {"wd5": 1}})
        self.assertEqual(man["boards"]["polled"], 2)

    def test_poll_paced_with_groups_polls_only_those_and_leaves_needs_ip_to_the_plan(self):
        bs = [wd("a", "wd12"), wd("b", "wd8"), wd("c", "wd5")]
        polled = []

        def poll(b, pace):
            polled.append(b["company"])
            return []
        _, report = paced.poll_paced(bs, {}, blocked=frozenset({"wd5"}), poll=poll, groups=["workday-wd8"],
                                     pace_factory=lambda g: paced.ClusterPace(clock=FakeClock(),
                                                                              sleep=lambda d: None))
        self.assertEqual(polled, ["b"])
        self.assertEqual([r["board"] for r in report], [board_key(bs[1])])

    def test_paced_plan_cli_writes_groups_output_and_blocked_report(self):
        bd = os.path.join(self.d, "boards")
        os.makedirs(bd)
        boards.write(os.path.join(bd, "x.ndjson"), [wd("a", "wd12"), wd("b", "wd5"),
                                                    {"company": "P", "ats": "personio", "slug": "p"}])
        gh_out, out = os.path.join(self.d, "gh_out"), os.path.join(self.d, "out")
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_OUTPUT": gh_out}):
            cli.main(["paced-plan", "--boards", bd, "--out", out])
        self.assertEqual(open(gh_out).read(), 'groups=["personio", "workday-wd12"]\n')
        with open(os.path.join(out, "report-paced-blocked.json"), encoding="utf-8") as f:
            self.assertEqual([r["cluster"] for r in json.load(f)], ["wd5"])
        self.assertEqual(paced.expected_minutes("workday-wd12", 300), 60.0)
        self.assertEqual(paced.expected_minutes("personio", 600), 10.0)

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
