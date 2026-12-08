"""jobscanner.gate: a scheduled run that duplicates a finished one is skipped."""
import unittest
from datetime import datetime, timezone

from jobscanner import gate as g

NOW = datetime(2026, 12, 8, 11, 0, tzinfo=timezone.utc)


def run(i, created, title="scan (scheduled)", status="completed", conclusion="success"):
    return {"id": i, "created_at": created, "display_title": title, "status": status, "conclusion": conclusion}


def jobs(table):
    return lambda rid: table.get(rid, [])


class GateTests(unittest.TestCase):
    def test_finished_scheduled_run_in_the_window_makes_a_duplicate(self):
        runs = [run(2, "2026-12-08T10:48:00Z"), run(1, "2026-12-08T10:47:10Z")]
        dup = g.duplicate_of(runs, jobs({1: [{"name": "publish", "conclusion": "success"}]}), 2, "publish", NOW)
        self.assertEqual(dup["id"], 1)

    def test_a_skipped_run_does_not_count(self):
        # Run 1 was itself a duplicate (its work job skipped): run 2 must not skip because of it.
        runs = [run(2, "2026-12-08T10:48:00Z"), run(1, "2026-12-08T06:00:00Z")]
        table = {1: [{"name": "gate", "conclusion": "success"}, {"name": "publish", "conclusion": "skipped"}]}
        self.assertIsNone(g.duplicate_of(runs, jobs(table), 2, "publish", NOW))

    def test_failed_cancelled_and_manual_runs_do_not_count(self):
        ok = [{"name": "publish", "conclusion": "success"}]
        runs = [run(1, "2026-12-08T10:47:00Z", conclusion="failure"),
                run(3, "2026-12-08T10:40:00Z", conclusion="cancelled"),
                run(4, "2026-12-08T10:30:00Z", title="scan (manual)"),
                run(5, "2026-12-08T10:20:00Z", status="in_progress", conclusion=None)]
        self.assertIsNone(g.duplicate_of(runs, jobs({i: ok for i in (1, 3, 4, 5)}), 2, "publish", NOW))

    def test_runs_older_than_the_window_do_not_count(self):
        runs = [run(1, "2026-12-08T04:59:00Z")]   # 6 h 1 min before NOW
        self.assertIsNone(g.duplicate_of(runs, jobs({1: [{"name": "publish", "conclusion": "success"}]}),
                                         2, "publish", NOW))

    def test_manual_run_writes_skip_false_without_calling_the_api(self):
        import os
        import tempfile
        from unittest import mock
        out = os.path.join(tempfile.mkdtemp(), "out")
        with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": out}), \
                mock.patch.object(g, "_get", side_effect=AssertionError("no API call")):
            g.main(["--work-job", "publish", "--scheduled", "false"])
        self.assertEqual(open(out).read(), "skip=false\n")


if __name__ == "__main__":
    unittest.main()
