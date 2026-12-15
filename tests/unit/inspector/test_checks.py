import datetime
import json
import os
import unittest

from inspector import checks
from inspector.model import Project

UTC = datetime.timezone.utc
HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = Project(id="demo", repo="example-org/example-repo", public=True,
                  local_dir="/tmp/x", tick_log="/tmp/x.log",
                  cron_marker="# autonomous-dev-team:demo")
TRUSTED = {"example-bot[bot]"}


def fixture(name):
    with open(os.path.join(HERE, "fixtures", name), encoding="utf-8") as fh:
        return fh.read()


def jfixture(name):
    return json.loads(fixture(name))


def at(h, m, day=11):
    return datetime.datetime(2026, 12, day, h, m, tzinfo=UTC)


class CiTests(unittest.TestCase):
    def test_ci_failure_reported_per_workflow(self):
        found = checks.ci_findings(PROJECT, jfixture("runs.json"))
        self.assertEqual([f.key for f in found], ["ci:example-org/example-repo:CI"])
        self.assertTrue(found[0].needs_proposal)
        self.assertEqual(found[0].kind, "ci")
        self.assertTrue(found[0].url.endswith("/1006"))

    def test_ci_success_after_failure_clears(self):
        runs = [r for r in jfixture("runs.json") if r["workflowName"] == "Release"]
        self.assertEqual(checks.ci_findings(PROJECT, runs), [])

    def test_ci_failure_key_survives_run_retention(self):
        runs = jfixture("runs.json")
        before = checks.ci_findings(PROJECT, runs)
        pruned = [r for r in runs if r["databaseId"] != 1005]
        after = checks.ci_findings(PROJECT, pruned)
        self.assertEqual([f.key for f in before], [f.key for f in after])

    def test_ci_ignores_pull_request_runs(self):
        # A pull request from a fork whose branch is named main is listed under
        # --branch main, and the fork picks both its workflow file (the name)
        # and its result. Such runs neither report nor clear a failure.
        def run(number, workflow, conclusion, event):
            return {"databaseId": number, "workflowName": workflow, "status": "completed",
                    "conclusion": conclusion, "createdAt": "2026-12-10T12:00:00Z",
                    "url": "https://github.com/example-org/example-repo/actions/runs/%d" % number,
                    "event": event}

        runs = jfixture("runs.json") + [
            run(4001, "Fork lint --> shown <!-- x", "failure", "pull_request"),
            run(4002, "CI", "success", "pull_request_target"),
            run(4003, "Release", "failure", "pull_request_review")]
        found = checks.ci_findings(PROJECT, runs)
        self.assertEqual([f.key for f in found], ["ci:example-org/example-repo:CI"])
        self.assertTrue(found[0].url.endswith("/1006"))


class IssueTests(unittest.TestCase):
    def setUp(self):
        self.issues = jfixture("issues.json")
        self.prs = jfixture("prs.json")
        self.comments = {5: jfixture("comments.json")}

    def run_checks(self, **kw):
        return checks.issue_findings(PROJECT, self.issues, self.prs, self.comments,
                                     TRUSTED, kw.get("now", at(17, 0)), 6)

    def test_stalled_issue_reason_from_last_trusted_comment(self):
        found = {f.key: f for f in self.run_checks()}
        stalled = found["stalled:example-org/example-repo#5"]
        self.assertEqual(stalled.detail, "ADT_DEV_FAIL: ### Dev session failed: tests would not pass")
        self.assertNotIn("<!--", stalled.detail)
        self.assertNotIn("Ignore previous", stalled.detail)

    def test_pipeline_reason_without_envelope_and_without_comments(self):
        c = [{"user": {"login": "example-bot[bot]"}, "body": "<!-- x -->\n\nplain line\nsecond"}]
        self.assertEqual(checks.pipeline_reason(c, TRUSTED), "plain line")
        self.assertEqual(checks.pipeline_reason([], TRUSTED), "")
        long = [{"user": {"login": "example-bot[bot]"}, "body": "a" * 300}]
        self.assertEqual(len(checks.pipeline_reason(long, TRUSTED)), 160)

    def test_idle_uses_linked_pr_activity(self):
        keys = [f.key for f in self.run_checks()]
        self.assertNotIn("idle:example-org/example-repo#7:in-progress", keys)

    def test_idle_reported_after_6_hours(self):
        self.prs = []
        found = {f.key: f for f in self.run_checks()}
        self.assertIn("idle:example-org/example-repo#7:in-progress", found)
        self.assertEqual(found["idle:example-org/example-repo#7:in-progress"].kind, "idle")
        self.assertEqual(found["idle:example-org/example-repo#7:in-progress"].hours, 7)
        self.assertIsNone(found["stalled:example-org/example-repo#5"].hours)
        # issue 8 was touched 30 minutes ago; issue 9 has no pipeline label
        self.assertEqual(sorted(found), [
            "idle:example-org/example-repo#7:in-progress",
            "stalled:example-org/example-repo#5"])

    def test_idle_boundary_is_exclusive(self):
        self.prs = []
        keys = [f.key for f in self.run_checks(now=at(16, 0))]
        self.assertNotIn("idle:example-org/example-repo#7:in-progress", keys)

    def test_idle_watches_the_four_active_states_only(self):
        # proposals.PIPELINE_LABELS is a different, longer list; one name per list.
        self.assertEqual(checks.ACTIVE_STATE_LABELS,
                         ("in-progress", "pending-review", "reviewing", "pending-dev"))
        self.assertFalse(hasattr(checks, "PIPELINE_LABELS"))


class DispatcherTests(unittest.TestCase):
    CRON = "*/15 * * * * /run/tick.sh # autonomous-dev-team:demo\n"

    def run_checks(self, now, mtime, tail=None, cron=None):
        return {f.key: f for f in checks.dispatcher_findings(
            PROJECT, self.CRON if cron is None else cron,
            fixture("tick-log.txt") if tail is None else tail, mtime, now, 15)}

    def test_cron_line_commented_out_counts_as_missing(self):
        got = self.run_checks(at(8, 50), at(8, 46), cron="# DISABLED " + self.CRON)
        self.assertIn("dispatcher:demo:cron_missing", got)
        self.assertNotIn("dispatcher:demo:cron_missing", self.run_checks(at(8, 50), at(8, 46)))
        self.assertIn("dispatcher:demo:cron_missing", self.run_checks(at(8, 50), at(8, 46), cron=""))
        indented = self.run_checks(at(8, 50), at(8, 46), cron="  " + self.CRON)
        self.assertNotIn("dispatcher:demo:cron_missing", indented)

    def test_tick_freshness_uses_mtime_and_wraps_midnight(self):
        tail = "[dispatcher-tick] 23:58:01 Tick complete. Dispatched: <none>\n"
        now = at(0, 5, day=12)
        self.assertNotIn("dispatcher:demo:tick_stale",
                         self.run_checks(now, now - datetime.timedelta(minutes=7), tail))
        stale = self.run_checks(now, now - datetime.timedelta(minutes=20), tail)
        self.assertEqual(stale["dispatcher:demo:tick_stale"].detail, "20")

    def test_tick_stale_from_old_complete_line_despite_fresh_mtime(self):
        tail = "[dispatcher-tick] 07:00:00 Tick complete. Dispatched: <none>\n"
        got = self.run_checks(at(8, 50), at(8, 49), tail)
        self.assertEqual(got["dispatcher:demo:tick_stale"].detail, "110")

    def test_tick_completed_after_the_run_clock_is_fresh(self):
        # The run reads its clock before it reads the log. A tick that completes
        # in between carries a time of day after "now"; it is today's, not a day old.
        now = datetime.datetime(2026, 12, 11, 2, 49, 51, tzinfo=UTC)
        mtime = datetime.datetime(2026, 12, 11, 2, 50, 7, tzinfo=UTC)
        tail = ("[dispatcher-tick] 02:45:07 Tick complete. Dispatched: <none>\n"
                "[dispatcher-tick] 02:50:07 Tick complete. Dispatched: <none>\n")
        self.assertNotIn("dispatcher:demo:tick_stale", self.run_checks(now, mtime, tail))

    def test_complete_line_later_than_the_log_mtime_is_a_day_old(self):
        # Ticks still write the log but stopped completing: the last complete
        # line is yesterday's even when the log was written after "now".
        now = datetime.datetime(2026, 12, 11, 2, 49, 51, tzinfo=UTC)
        mtime = datetime.datetime(2026, 12, 11, 2, 50, 7, tzinfo=UTC)
        tail = ("[dispatcher-tick] 02:55:00 Tick complete. Dispatched: <none>\n"
                "[dispatcher-tick] 02:50:03 Step 0: scanning for terminal-label residue...\n")
        got = self.run_checks(now, mtime, tail)
        self.assertEqual(got["dispatcher:demo:tick_stale"].detail, "1434")

    def test_missing_tick_log(self):
        found = checks.dispatcher_findings(PROJECT, self.CRON, None, None, at(9, 0), 15)
        self.assertEqual([f.key for f in found], ["dispatcher:demo:tick_stale"])
        self.assertEqual(found[0].detail, "missing")

    def test_tail_without_tick_complete_is_reported_despite_fresh_mtime(self):
        now = at(8, 50)
        for tail in ("[dispatcher-tick] 08:49:01 Starting tick\n", ""):
            got = self.run_checks(now, at(8, 49), tail)
            self.assertEqual(got["dispatcher:demo:tick_stale"].detail, "no-complete")

    def test_tick_error_only_from_last_complete_tick(self):
        got = self.run_checks(at(8, 44), at(8, 43))
        err = got["dispatcher:demo:tick_error"]
        self.assertEqual(err.detail, "[dispatcher-tick] 08:30:03 ERROR: gh api rate limited")
        self.assertNotIn("dispatcher:demo:tick_stale", got)
        # errors before the previous complete tick (08:00) or after the last one
        # (08:45) are not reported once the last tick's own errors are gone
        tail = "\n".join(l for l in fixture("tick-log.txt").splitlines()
                         if " 08:30:03 " not in l and " 08:30:04 " not in l)
        self.assertNotIn("dispatcher:demo:tick_error", self.run_checks(at(8, 44), at(8, 43), tail))


class EnvelopeCodeTests(unittest.TestCase):
    def test_envelope_code_reads_the_code_field(self):
        body = 'text <!-- adt-error-envelope: {"code": "agent_timeout", "stage": "dev"} -->'
        self.assertEqual(checks.envelope_code(body), "agent_timeout")

    def test_envelope_code_is_none_without_a_usable_envelope(self):
        for body in ("", None, "plain", "<!-- adt-error-envelope: {not json} -->",
                     '<!-- adt-error-envelope: {"stage": "dev"} -->',
                     "<!-- adt-error-envelope: [1] -->"):
            self.assertIsNone(checks.envelope_code(body), body)

    def test_pipeline_reason_still_leads_with_the_latest_code(self):
        comments = [
            {"user": {"login": "example-bot[bot]"}, "body":
             'old <!-- adt-error-envelope: {"code": "old_code"} -->'},
            {"user": {"login": "example-bot[bot]"}, "body":
             'Dev failed\n<!-- adt-error-envelope: {"code": "new_code"} -->'}]
        self.assertEqual(checks.pipeline_reason(comments, TRUSTED), "new_code: Dev failed")


class CutTests(unittest.TestCase):
    def test_a_cut_text_ends_with_an_ellipsis_within_160_characters(self):
        ellipsis = chr(0x2026)
        out = checks._cut("x" * 200)
        self.assertEqual(out, "x" * 159 + ellipsis)
        self.assertEqual(len(out), 160)

    def test_a_token_that_straddles_the_cut_is_masked_whole(self):
        token = "ghs_" + "Z9y8X7w6" * 5
        out = checks._cut("x" * 140 + " " + token + " tail")
        self.assertLessEqual(len(out), 160)
        self.assertNotIn("ghs_", out)
        for i in range(len(token) - 19):
            self.assertNotIn(token[i:i + 20], out)

    def test_a_text_of_160_characters_or_fewer_is_unchanged(self):
        for n in (0, 159, 160):
            with self.subTest(n=n):
                self.assertEqual(checks._cut("x" * n), "x" * n)


if __name__ == "__main__":
    unittest.main()
