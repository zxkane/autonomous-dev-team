import datetime
import json
import os
import stat
import tempfile
import unittest

from inspector import state as st

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 11, 17, 30, tzinfo=UTC)


def _record(**kw):
    base = dict(kind="ci", project="p", repo="example-org/example-repo",
                status="active", first_seen=NOW, last_seen=NOW,
                status_changed=NOW, posted=False, issue=None,
                ids=frozenset(), severity=None, title="t")
    base.update(kw)
    return st.Record(**base)


class StateStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, "nested", "state")
        self.store = st.StateStore(self.dir)

    def test_load_missing_is_empty(self):
        s = self.store.load()
        self.assertEqual((s.findings, s.created, s.threads, s.attempts), ({}, {}, {}, {}))

    def test_state_saved_atomically_with_mode_600(self):
        s = st.State()
        s.findings["k"] = _record(ids=frozenset({"CVE-1", "GHSA-a"}), issue="example-org/example-repo#3")
        s.threads["example-org/example-repo#3"] = "1700000000.000100"
        s.attempts["k"] = 2
        s.created["2026-12-12"] = 1
        self.store.save(s)
        path = os.path.join(self.dir, "state.json")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        self.assertEqual([n for n in os.listdir(self.dir) if n != "state.json"], [])
        back = self.store.load()
        self.assertEqual(back.findings["k"], s.findings["k"])
        self.assertEqual(back.threads, s.threads)
        self.assertEqual(back.attempts, {"k": 2})
        self.assertEqual(back.created, {"2026-12-12": 1})
        json.load(open(path))

    def test_failed_replace_keeps_old_file(self):
        self.store.save(st.State())
        s = st.State()
        s.attempts["x"] = 1
        orig = os.replace
        os.replace = lambda *a: (_ for _ in ()).throw(OSError("boom"))
        try:
            with self.assertRaises(OSError):
                self.store.save(s)
        finally:
            os.replace = orig
        self.assertEqual(self.store.load().attempts, {})
        self.assertEqual(os.listdir(self.dir), ["state.json"])

    def test_append_run_and_last_success(self):
        self.store.append_run({"a": 1})
        self.store.append_run({"a": 2})
        path = os.path.join(self.dir, "runs.jsonl")
        lines = open(path).read().splitlines()
        self.assertEqual([json.loads(x)["a"] for x in lines], [1, 2])
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.store.write_last_success(NOW)
        p = os.path.join(self.dir, st.LAST_SUCCESS_FILE)
        self.assertEqual(open(p).read().strip(), NOW.isoformat())
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)

    def test_lock_times_out(self):
        with self.store.lock(0.2):
            with self.assertRaises(st.LockTimeout):
                with self.store.lock(0.2):
                    self.fail("second lock must not be acquired")
        with self.store.lock(0.2):
            pass

    def test_mark_posted_and_set_issue(self):
        s = st.State()
        s.findings["k"] = _record()
        s.mark_posted("k")
        self.assertTrue(s.findings["k"].posted)
        s.set_issue("k", "example-org/example-repo#9")
        self.assertEqual(s.findings["k"].issue, "example-org/example-repo#9")
        self.store.save(s)
        self.assertEqual(self.store.load().findings["k"].issue, "example-org/example-repo#9")

    def test_created_counts_by_local_calendar_date(self):
        s = st.State()
        # 17:30 UTC on the 11th is 01:30 on the 12th in Shanghai.
        self.assertEqual(s.created_today(NOW, "Asia/Shanghai"), 0)
        s.add_created(NOW, "Asia/Shanghai")
        s.add_created(NOW, "Asia/Shanghai")
        self.assertEqual(s.created, {"2026-12-12": 2})
        self.assertEqual(s.created_today(NOW, "Asia/Shanghai"), 2)
        self.assertEqual(s.created_today(NOW, "UTC"), 0)

    def test_review_failures_round_trip(self):
        s = st.State()
        s.review_failures["k"] = st.ReviewFailure(at=NOW, ids=("GHSA-a", "CVE-1"))
        self.store.save(s)
        back = self.store.load()
        self.assertEqual(back.review_failures, s.review_failures)
        self.assertEqual(s.to_json()["review_failures"],
                         {"k": {"at": NOW.isoformat(), "ids": ["GHSA-a", "CVE-1"]}})
        self.assertEqual(st.State.from_json({"findings": {}}).review_failures, {})

    def test_detach_issue(self):
        ref = "example-org/example-repo#9"
        s = st.State()
        s.findings["issue"] = _record(kind="cveissue", issue=ref)
        s.findings["a"] = _record(kind="cve", issue=ref)
        s.findings["b"] = _record(kind="cve", issue=ref)
        s.findings["ci"] = _record(kind="ci", issue="example-org/example-repo#7")
        s.threads[ref] = "1700000000.000100"
        self.assertEqual(s.detach_issue(ref), 3)
        self.assertNotIn("issue", s.findings)
        self.assertIsNone(s.findings["a"].issue)
        self.assertIsNone(s.findings["b"].issue)
        self.assertEqual(s.findings["ci"].issue, "example-org/example-repo#7")
        self.assertEqual(s.threads[ref], "1700000000.000100")
        self.assertEqual(s.detach_issue("example-org/example-repo#7"), 1)
        self.assertIn("ci", s.findings)
        self.assertIsNone(s.findings["ci"].issue)
        self.assertEqual(s.detach_issue("example-org/example-repo#99"), 0)

    def test_local_day(self):
        when = datetime.datetime(2026, 12, 12, 17, 0, tzinfo=UTC)
        self.assertEqual(st.local_day(when, "Asia/Shanghai"), datetime.date(2026, 12, 13))


if __name__ == "__main__":
    unittest.main()
