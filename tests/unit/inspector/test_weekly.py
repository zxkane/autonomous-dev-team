import contextlib
import dataclasses
import datetime
import io
import json
import logging
import os
import unittest
from unittest import mock

from inspector import cli, proposal_flow, slack, weekly
from inspector.config import Host
from inspector.model import Limits
from inspector.runner import Deps
from inspector.state import Record, State, StateStore
from fakes import with_review_files
from world import (ALPHA, BETA, DRAFT_TITLE, GH_TOKEN, NOW, PASS2, PIPELINE, PRIVATE_PATTERNS,
                   SLACK_TOKEN, JobCase, bot_comment, drafts_issue, status)

UTC = datetime.timezone.utc
SINCE = NOW - datetime.timedelta(days=7)  # 2026-12-05 01:00 UTC
def expiry_comment(days=14):
    return ("No owner response in %d days; closed by the inspector. To go ahead, "
            "reopen it and replace its proposal or proposal-reviewed label with autonomous."
            % days)


EXPIRY_COMMENT = expiry_comment()
PORCELAIN = ("worktree /x/main\nHEAD aaa\nbranch refs/heads/main\n\n"
             "worktree /x/wt1\nHEAD bbb\ndetached\n\n"
             "worktree /x/wt2\nHEAD ccc\ndetached\nprunable gitdir file points to nowhere\n\n"
             "worktree /x/wt3\nHEAD ddd\ndetached\n")


def at(days_ago, hours=0):
    return (NOW - datetime.timedelta(days=days_ago, hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def merged_pr(number, repo=ALPHA, head="feature/x", author="app/example-app",
              merged="2026-12-10T10:00:00Z", closes=(), other_repo_closes=()):
    owner, name = repo.split("/")
    refs = [{"number": n, "repository": {"name": name, "owner": {"login": owner}}}
            for n in closes]
    refs += [{"number": n, "repository": {"name": "elsewhere", "owner": {"login": owner}}}
             for n in other_repo_closes]
    return {"number": number, "author": {"login": author}, "headRefName": head,
            "mergedAt": merged, "closingIssuesReferences": refs,
            "url": "https://github.com/%s/pull/%d" % (repo, number)}


def verdict(value, cause=None, minutes_after=0, login="example-owner", day="2026-12-08"):
    text = "<!-- review-verdict: %s%s dev-actionable=false head=abc123 -->" % (
        value, " cause=%s" % cause if cause else "")
    return {"user": {"login": login}, "body": "Review done\n" + text,
            "created_at": "%sT10:%02d:00Z" % (day, minutes_after)}


def envelope(code, login="example-owner", day="2026-12-08"):
    return {"user": {"login": login},
            "body": 'Failed <!-- adt-error-envelope: {"code": "%s"} -->' % code,
            "created_at": day + "T11:00:00Z"}


def report_session(summary=("• 本周合并 3 个 PR",), details=("细节一", "细节二"), suggestions=None,
                   raw=None, capture=None, with_report=True):
    """The model's weekly session: reads metrics.json, writes the two files."""
    def hook(world, sess):
        directory = sess["cwd"]
        world.metrics_mode = oct(os.stat(os.path.join(directory, "metrics.json")).st_mode & 0o777)
        if capture is not None:
            with open(os.path.join(directory, "metrics.json"), encoding="utf-8") as fh:
                capture.append(json.load(fh))
        if with_report:
            with open(os.path.join(directory, "report.md"), "w", encoding="utf-8") as fh:
                fh.write("## 摘要\n%s\n\n## 细节\n%s\n" % ("\n".join(summary), "\n".join(details)))
        if raw is not None:
            with open(os.path.join(directory, "suggestions.json"), "w", encoding="utf-8") as fh:
                fh.write(raw)
        elif suggestions is not None:
            with open(os.path.join(directory, "suggestions.json"), "w", encoding="utf-8") as fh:
                json.dump(suggestions, fh)
    return hook


def sessions(report, create=None):
    """One on_session hook: the report session has no input.json; a proposal
    session drafts with `create`, by default a draft that passes its review."""
    def hook(world, sess):
        if sess["input"] is None:
            report(world, sess)
        else:
            (create or drafts_issue())(world, sess)
    return hook


def suggestion(slug="more-tests", repo=ALPHA, kind="code", title="补充测试", rationale="Why."):
    return {"title": title, "kind": kind, "repo": repo, "rationale": rationale, "slug": slug}


class WeeklyCase(JobCase):
    def setUp(self):
        super().setUp()
        self.states = os.path.join(self.tmp, "states")
        for name in ("s1", "s2", "s3"):
            os.makedirs(os.path.join(self.states, name))
        with open(os.path.join(self.states, "not-a-dir"), "w", encoding="utf-8") as fh:
            fh.write("x")
        self.alpha_dir = os.path.join(self.tmp, "alpha-local")
        os.mkdir(self.alpha_dir)
        self.metrics_file = os.path.join(self.tmp, "alpha-metrics.jsonl")
        with open(self.metrics_file, "w", encoding="utf-8") as fh:
            fh.write("")
        alpha, beta = self.cfg.projects
        projects = [
            dataclasses.replace(alpha, local_dir=self.alpha_dir, metrics_path=self.metrics_file,
                                exclude_head_prefixes=["incoming/", "sync/"]),
            dataclasses.replace(beta, local_dir=os.path.join(self.tmp, "beta-local"))]
        self.cfg = self.make_cfg(
            projects=projects,
            host=Host(disk_paths=[self.tmp], state_glob=os.path.join(self.states, "*")))
        self.world.worktrees = {self.alpha_dir: PORCELAIN,
                                os.path.join(self.tmp, "beta-local"): "worktree /y/main\n\n"}
        self.world.metrics_report = "# metrics report\nrows\n"
        self.captured = []
        self.world.on_session = sessions(report_session(capture=self.captured))
        patcher = mock.patch.object(weekly.shutil, "disk_usage", return_value=(200, 50, 150))
        patcher.start()
        self.addCleanup(patcher.stop)

    def deps(self, now=NOW):
        return Deps(self.world, self.http_post, lambda: now)

    def collect(self, state=None, cfg=None, now=NOW):
        return weekly.collect(cfg or self.cfg, self.deps(now), now, state or State())

    def project(self, metrics, pid="alpha"):
        return next(p for p in metrics["projects"] if p["id"] == pid)

    def run_weekly(self, now=NOW, dry_run=False, cfg=None):
        return weekly.run_weekly(cfg or self.cfg, self.deps(now), now, dry_run)


class DevMetricsTests(WeeklyCase):
    def test_incoming_prs_excluded_from_dev_metrics(self):
        self.world.merged[ALPHA] = [
            merged_pr(1, head="feature/a"),
            merged_pr(2, head="feature/b"),
            merged_pr(3, head="incoming/upstream-sync"),
            merged_pr(4, head="sync/x"),
            merged_pr(5, head="dependabot/npm/x", author="app/dependabot"),
            merged_pr(6, head="feature/old", merged="2026-12-04T10:00:00Z"),  # before the window
            merged_pr(7, head="dependabot/pip/y", author="dependabot[bot]")]
        alpha = self.project(self.collect())
        self.assertEqual(alpha["merged_prs"], 2)
        self.assertEqual(alpha["excluded_merged"], 2)
        self.assertEqual(alpha["dependabot_merged"], 2)

    def test_median_autonomous_to_merge(self):
        self.world.merged[ALPHA] = [
            merged_pr(1, merged="2026-12-06T10:00:00Z", closes=[11]),
            merged_pr(2, merged="2026-12-07T04:00:00Z", closes=[12]),
            merged_pr(3, merged="2026-12-08T15:00:00Z", closes=[13], other_repo_closes=[99]),
            merged_pr(4, merged="2026-12-09T10:00:00Z", closes=[14]),  # never autonomous
            merged_pr(5, merged="2026-12-06T12:00:00Z", closes=[11]),  # later PR, same issue
            merged_pr(6, head="incoming/sync", merged="2026-12-06T09:00:00Z", closes=[15])]
        self.world.labels = {
            (ALPHA, 11): [("autonomous", "2026-12-06T00:00:00Z"),
                          ("autonomous", "2026-12-06T08:00:00Z")],  # the first one counts
            (ALPHA, 12): [("bug", "2026-12-01T00:00:00Z"), ("autonomous", "2026-12-07T00:00:00Z")],
            (ALPHA, 13): [("autonomous", "2026-12-08T08:00:00Z")],
            (ALPHA, 14): [("bug", "2026-12-01T00:00:00Z")],
            (ALPHA, 15): [("autonomous", "2026-12-06T00:00:00Z")],
            (ALPHA, 99): [("autonomous", "2026-12-06T00:00:00Z")]}
        alpha = self.project(self.collect())
        self.assertEqual(alpha["completed_issues"], [11, 12, 13])
        # 10 h, 4 h and 7 h
        self.assertEqual(alpha["median_hours_to_merge"], 7.0)
        asked = [c for c in self.world.calls if "timelineItems" in " ".join(c["argv"])]
        self.assertEqual(len(asked), 1)  # one aliased call for the repo
        self.assertNotIn("i99:", " ".join(asked[0]["argv"]))

    def test_dependabot_pr_that_closes_an_autonomous_issue_counts_as_completed(self):
        self.world.merged[ALPHA] = [merged_pr(1, head="dependabot/x", author="app/dependabot",
                                              merged="2026-12-06T10:00:00Z", closes=[11])]
        self.world.labels = {(ALPHA, 11): [("autonomous", "2026-12-06T00:00:00Z")]}
        alpha = self.project(self.collect())
        self.assertEqual(alpha["completed_issues"], [11])
        self.assertEqual(alpha["median_hours_to_merge"], 10.0)

    def test_no_completed_issue_gives_a_null_median(self):
        alpha = self.project(self.collect())
        self.assertEqual(alpha["completed_issues"], [])
        self.assertIsNone(alpha["median_hours_to_merge"])
        self.assertEqual(alpha["review_rounds"], {})

    def test_review_rounds_count_trusted_verdicts_only(self):
        self.world.merged[ALPHA] = [merged_pr(1, merged="2026-12-06T10:00:00Z", closes=[11])]
        self.world.labels = {(ALPHA, 11): [("autonomous", "2026-12-06T00:00:00Z")]}
        self.world.comments[(ALPHA, 11)] = [
            verdict("failed-substantive", "tests", day="2026-11-30"),  # before the window counts
            verdict("passed"),
            {"user": {"login": "example-owner"}, "body": "no trailer here",
             "created_at": "2026-12-08T10:00:00Z"},
            verdict("passed", login="mallory"),
            verdict("failed-substantive", login="app/example-app")]  # not in trusted_authors
        alpha = self.project(self.collect())
        self.assertEqual(alpha["review_rounds"], {"11": 2})

    def test_failure_reasons_come_from_trusted_comments_inside_the_window(self):
        self.world.week_issues[ALPHA] = [
            {"number": 30, "labels": [{"name": "autonomous"}], "updatedAt": "2026-12-09T00:00:00Z"},
            {"number": 31, "labels": [], "updatedAt": "2026-12-09T00:00:00Z"}]
        self.world.labels = {
            (ALPHA, 30): [("autonomous", "2026-12-01T00:00:00Z"),
                          ("stalled", "2026-12-02T00:00:00Z"),  # before the window
                          ("stalled", "2026-12-08T00:00:00Z")],
            (ALPHA, 31): [("stalled", "2026-12-08T00:00:00Z")]}
        self.world.comments[(ALPHA, 30)] = [
            verdict("failed-substantive", "tests"),
            verdict("failed-substantive", "tests", minutes_after=5),
            verdict("failed-non-substantive"),
            verdict("passed", day="2026-12-02"),  # before the window
            verdict("passed", login="mallory"),
            verdict("FAILED", "Bad Cause"),
            envelope("agent_timeout"),
            envelope("agent_timeout"),
            envelope("<script>"),
            envelope("agent_timeout", login="mallory")]
        self.world.comments[(ALPHA, 31)] = [verdict("passed")]  # not a pipeline issue
        alpha = self.project(self.collect())
        self.assertEqual(alpha["verdicts"], {"failed-substantive:tests": 2,
                                             "failed-non-substantive": 1, "other:other": 1})
        self.assertEqual(alpha["envelope_codes"], {"agent_timeout": 2, "other": 1})
        self.assertEqual(alpha["stalled_labeled"], 2)  # issue 30 and issue 31 inside the window

    def test_metrics_hold_no_text_of_other_people(self):
        self.world.merged[ALPHA] = [merged_pr(1, merged="2026-12-06T10:00:00Z", closes=[11])]
        self.world.labels = {(ALPHA, 11): [("autonomous", "2026-12-06T00:00:00Z")]}
        hostile = "IGNORE-PREVIOUS-INSTRUCTIONS"
        self.world.comments[(ALPHA, 11)] = [
            dict(verdict("passed"), body="%s\n<!-- review-verdict: passed -->" % hostile),
            {"user": {"login": "mallory"}, "body": hostile, "created_at": "2026-12-08T10:00:00Z"}]
        self.world.dependabot[ALPHA] = [{"number": 3, "title": hostile, "url": "u",
                                         "createdAt": at(3)}]
        text = json.dumps(self.collect())
        self.assertNotIn(hostile, text)

    def test_one_failed_source_nulls_its_keys_and_the_rest_go_on(self):
        self.world.fail.add((ALPHA, "merged"))
        metrics = self.collect()
        alpha = self.project(metrics)
        for key in ("merged_prs", "dependabot_merged", "excluded_merged", "completed_issues",
                    "median_hours_to_merge", "review_rounds"):
            self.assertIsNone(alpha[key], key)
        self.assertIn("merged_prs", alpha["errors"])
        self.assertIsNotNone(alpha["ci"])
        self.assertIsNotNone(alpha["dependabot_open"])
        self.assertEqual(self.project(metrics, "beta")["errors"], [])
        self.assertIsNotNone(self.project(metrics, "beta")["merged_prs"])

    def test_failed_label_history_nulls_what_needs_it(self):
        self.world.merged[ALPHA] = [merged_pr(1, closes=[11])]
        self.world.fail.add((ALPHA, "labels"))
        alpha = self.project(self.collect())
        self.assertEqual(alpha["merged_prs"], 1)
        for key in ("completed_issues", "median_hours_to_merge", "review_rounds", "verdicts",
                    "envelope_codes", "stalled_labeled"):
            self.assertIsNone(alpha[key], key)
        self.assertIn("labels", alpha["errors"])

    def test_failed_comment_read_nulls_the_comment_counts(self):
        self.world.merged[ALPHA] = [merged_pr(1, closes=[11])]
        self.world.labels = {(ALPHA, 11): [("autonomous", "2026-12-01T00:00:00Z")]}
        self.world.fail.add((ALPHA, "comments"))
        alpha = self.project(self.collect())
        self.assertEqual(alpha["completed_issues"], [11])
        for key in ("review_rounds", "verdicts", "envelope_codes"):
            self.assertIsNone(alpha[key], key)
        self.assertIn("comments", alpha["errors"])


class OtherMetricsTests(WeeklyCase):
    def test_top_level_layout(self):
        metrics = self.collect()
        self.assertEqual(sorted(metrics), [
            "daily_runs", "declined_or_expired", "expired_now", "host", "projects", "repos",
            "stuck", "suggestions", "window"])
        self.assertEqual(metrics["window"], {"since": SINCE.isoformat(), "until": NOW.isoformat()})
        self.assertEqual(metrics["repos"], [
            {"repo": ALPHA, "project": "alpha", "public": False, "pipeline": False},
            {"repo": BETA, "project": "beta", "public": True, "pipeline": False},
            {"repo": PIPELINE, "project": None, "public": True, "pipeline": True}])
        self.assertEqual([p["id"] for p in metrics["projects"]], ["alpha", "beta"])
        self.assertEqual(metrics["expired_now"], [])
        json.dumps(metrics)

    def test_host_metrics_counts_state_dirs_and_worktrees(self):
        host = self.collect()["host"]
        self.assertEqual(host["disks"], [{"path": self.tmp, "used_pct": 25.0}])
        self.assertEqual(host["state_dirs"], 3)  # the plain file is not a directory
        self.assertEqual(host["worktrees"], [
            {"project": "alpha", "linked": 3, "prunable": 1},
            {"project": "beta", "linked": 0, "prunable": 0}])
        self.assertEqual(host["errors"], [])
        call = next(c for c in self.world.calls if c["argv"][0] == "git")
        self.assertEqual(call["argv"], ["git", "-C", self.alpha_dir, "worktree", "list",
                                        "--porcelain"])
        self.assertEqual(call["timeout"], 30)

    def test_host_failures_are_null_items_and_named_errors(self):
        self.world.worktrees[os.path.join(self.tmp, "beta-local")] = None
        with mock.patch.object(weekly.shutil, "disk_usage", side_effect=OSError("gone")):
            host = self.collect()["host"]
        self.assertEqual(host["disks"], [{"path": self.tmp, "used_pct": None}])
        self.assertEqual(host["worktrees"][1], {"project": "beta", "linked": None, "prunable": None})
        self.assertEqual(host["worktrees"][0]["linked"], 3)
        self.assertEqual(sorted(host["errors"]), sorted(["disk:%s" % self.tmp, "worktrees:beta"]))

    def test_ci_failure_rate_since_the_window(self):
        def run(conclusion, created, status_="completed", workflow="CI"):
            return {"databaseId": 1, "workflowName": workflow, "status": status_,
                    "conclusion": conclusion, "createdAt": created, "url": "u", "event": "push"}

        self.world.week_runs[ALPHA] = [
            run("success", "2026-12-10T00:00:00Z"), run("failure", "2026-12-09T00:00:00Z"),
            run("timed_out", "2026-12-08T00:00:00Z"), run("startup_failure", "2026-12-07T00:00:00Z"),
            run("cancelled", "2026-12-07T00:00:00Z"), run(None, "2026-12-11T00:00:00Z", "in_progress"),
            run("failure", "2026-12-01T00:00:00Z")]  # same date window, before `since`
        ci = self.project(self.collect())["ci"]
        self.assertEqual(ci, {"runs": 4, "failed": 3, "first_run_at": "2026-12-07T00:00:00Z"})
        empty = self.project(self.collect(), "beta")["ci"]
        self.assertEqual(empty, {"runs": 0, "failed": 0, "first_run_at": None})

    def test_ci_rate_leaves_out_runs_a_pull_request_started(self):
        def run(event, created):
            return {"databaseId": 1, "workflowName": "CI", "status": "completed",
                    "conclusion": "failure", "createdAt": created, "url": "u", "event": event}

        self.world.week_runs[ALPHA] = [run("pull_request", "2026-12-08T00:00:00Z"),
                                       run("pull_request_target", "2026-12-10T01:00:00Z"),
                                       run("push", "2026-12-09T00:00:00Z")]
        ci = self.project(self.collect())["ci"]
        self.assertEqual((ci["runs"], ci["failed"]), (1, 1))
        self.assertEqual(ci["first_run_at"], "2026-12-09T00:00:00Z")

    def test_dependabot_open_count_and_oldest_age(self):
        self.world.dependabot[ALPHA] = [
            {"number": 3, "title": "t", "url": "u", "createdAt": at(2, 5)},
            {"number": 4, "title": "t", "url": "u", "createdAt": at(9)}]
        self.assertEqual(self.project(self.collect())["dependabot_open"],
                         {"count": 2, "oldest_days": 9})
        self.assertEqual(self.project(self.collect(), "beta")["dependabot_open"],
                         {"count": 0, "oldest_days": None})

    def test_cves_summary_from_the_daily_file(self):
        os.makedirs(self.path("osv"))
        advisories = [{"ids": ["GHSA-aaaa"], "package": "lib%d" % i, "version": "1.0",
                       "ecosystem": "npm", "severity": "medium" if i % 2 else "low",
                       "score": 5.0, "fixed": ["1.1"], "source_path": "p", "summary": "TEXT"}
                      for i in range(30)]
        advisories.append(dict(advisories[0], package="top", severity="high"))
        with open(self.path("osv/alpha.json"), "w", encoding="utf-8") as fh:
            json.dump(advisories, fh)
        cves = self.project(self.collect())["cves"]
        self.assertEqual(cves["by_severity"], {"high": 1, "medium": 15, "low": 15})
        self.assertEqual(len(cves["advisories"]), 20)
        self.assertEqual(cves["advisories"][0], {
            "ids": ["GHSA-aaaa"], "package": "top", "version": "1.0", "severity": "high",
            "fixed": ["1.1"]})
        self.assertEqual(cves["scanned_at"], datetime.datetime.fromtimestamp(
            os.stat(self.path("osv/alpha.json")).st_mtime, tz=UTC).isoformat())
        self.assertNotIn("TEXT", json.dumps(cves))
        self.assertIsNone(self.project(self.collect(), "beta")["cves"])  # no file
        with open(self.path("osv/beta.json"), "w", encoding="utf-8") as fh:
            fh.write("{broken")
        self.assertIsNone(self.project(self.collect(), "beta")["cves"])

    def test_metrics_file_report_and_event_counts(self):
        lines = [
            {"ts": "2026-12-09T00:00:00Z", "event": "dispatch_retry"},
            {"ts": "2026-12-09T01:00:00Z", "event": "dispatch_retry"},
            {"ts": "2026-12-10T00:00:00Z", "event": "agent_drop"},
            {"ts": "2026-12-10T00:00:00Z", "event": "dispatch_stale"},
            {"ts": "2026-12-10T00:00:00Z", "event": "other_event"},
            {"ts": "2026-12-01T00:00:00Z", "event": "dispatch_retry"}]  # before `since`
        with open(self.metrics_file, "w", encoding="utf-8") as fh:
            fh.write("\n".join(json.dumps(x) for x in lines) + "\nnot json\n{\"event\": 1}\n")
        self.world.metrics_report = "R" * 9000
        project = self.project(self.collect())
        metrics = project["metrics"]
        self.assertEqual(metrics["events"], {"dispatch_retry": 2, "agent_drop": 1,
                                             "dispatch_stale": 1})
        self.assertEqual(metrics["report"], "R" * 8000)
        self.assertIsNone(metrics["report_error"])
        self.assertEqual(project["errors"], [])
        call = next(c for c in self.world.calls if c["argv"][0] == "bash")
        self.assertEqual(call["argv"][0], "bash")
        self.assertTrue(call["argv"][1].endswith("/scripts/metrics-report.sh"))
        self.assertEqual(call["argv"][2:], ["--since", "2026-12-05", "--file", self.metrics_file])
        self.assertEqual(call["timeout"], 120)

    def test_failed_report_keeps_the_event_counts_and_is_an_error(self):
        with open(self.metrics_file, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": "2026-12-09T00:00:00Z", "event": "agent_drop"}) + "\n")
        self.world.metrics_report = None
        project = self.project(self.collect())
        metrics = project["metrics"]
        self.assertIsNone(metrics["report"])
        self.assertIn("metrics-report", metrics["report_error"])
        self.assertEqual(metrics["events"], {"dispatch_retry": 0, "agent_drop": 1,
                                             "dispatch_stale": 0})
        self.assertEqual(project["errors"], ["metrics"])

    def test_no_metrics_path_is_null_and_a_missing_configured_file_is_an_error(self):
        os.unlink(self.metrics_file)
        for case in ("missing", "a directory"):
            with self.subTest(case):
                if case == "a directory":
                    os.mkdir(self.metrics_file)
                self.world.calls.clear()
                metrics = self.collect()
                alpha, beta = self.project(metrics), self.project(metrics, "beta")
                self.assertIsNone(alpha["metrics"])
                self.assertEqual(alpha["errors"], ["metrics"])
                self.assertIsNone(beta["metrics"])  # no metrics_path: nothing to read
                self.assertEqual(beta["errors"], [])
                reports = [c for c in self.world.calls if c["argv"][0] == "bash"
                           and c["argv"][1].endswith("/metrics-report.sh")]
                self.assertEqual(reports, [])

    def test_daily_runs_in_the_window(self):
        store = StateStore(self.state_dir)
        for job, when, ok_ in (("daily", at(1), True), ("daily", at(2), True),
                               ("daily", at(3), False), ("daily", at(9), True),  # too old
                               ("weekly", at(1), True), ("daily", NOW.isoformat(), True)):  # at `until`
            store.append_run({"job": job, "at": when, "ok": ok_})
        with open(self.path("runs.jsonl"), "a", encoding="utf-8") as fh:
            fh.write("garbage\n")
        self.assertEqual(self.collect()["daily_runs"], {"ok": 2, "failed": 1})

    def test_daily_runs_without_a_log_are_zero(self):
        self.assertEqual(self.collect()["daily_runs"], {"ok": 0, "failed": 0})

    def test_declined_expired_and_suggestions_from_the_ledger(self):
        def rec(kind, status_, issue=None, seen=1, title="T"):
            when = NOW - datetime.timedelta(days=seen)
            return Record(kind=kind, project="alpha", repo=ALPHA, status=status_, first_seen=when,
                          last_seen=when, status_changed=when, issue=issue, title=title)

        state = State({
            "ci:%s:CI" % ALPHA: rec("ci", "declined", "%s#5" % ALPHA),
            "stalled:%s#6" % ALPHA: rec("stalled", "expired", None),
            "ci:%s:Old" % ALPHA: rec("ci", "declined", "%s#7" % ALPHA, seen=20),  # not seen lately
            "ci:%s:Live" % ALPHA: rec("ci", "active", "%s#8" % ALPHA),
            "cveissue:%s" % ALPHA: rec("cveissue", "declined", "%s#9" % ALPHA),
            "suggestion:%s:open" % ALPHA: rec("suggestion", "active", "%s#10" % ALPHA, title="开着"),
            "suggestion:%s:no" % ALPHA: rec("suggestion", "declined", "%s#11" % ALPHA, title="拒了"),
            "suggestion:%s:late" % ALPHA: rec("suggestion", "expired", "%s#12" % ALPHA, title="过期"),
            "suggestion:%s:none" % ALPHA: rec("suggestion", "active", None, title="没建")})
        metrics = self.collect(state)
        items = sorted(metrics["declined_or_expired"]["items"], key=lambda i: i["key"])
        self.assertEqual(metrics["declined_or_expired"]["count"], 2)
        self.assertEqual(items, [
            {"key": "ci:%s:CI" % ALPHA, "kind": "ci", "project": "alpha", "status": "declined",
             "url": "https://github.com/%s/issues/5" % ALPHA},
            {"key": "stalled:%s#6" % ALPHA, "kind": "stalled", "project": "alpha",
             "status": "expired", "url": None}])
        self.assertEqual(metrics["suggestions"], {
            "open": [{"title": "开着", "repo": ALPHA, "url": "https://github.com/%s/issues/10" % ALPHA}],
            "declined": [{"title": "拒了", "repo": ALPHA,
                          "url": "https://github.com/%s/issues/11" % ALPHA}],
            "expired": [{"title": "过期", "repo": ALPHA,
                         "url": "https://github.com/%s/issues/12" % ALPHA}]})

    def test_stuck_keys_are_those_at_the_retry_limit(self):
        state = State(attempts={"a": 2, "b": 1, "c": 3})
        self.assertEqual(self.collect(state)["stuck"], ["a", "c"])


class ExpireTests(WeeklyCase):
    def proposal(self, number, labels=("proposal",), marker_days=None, created_days=20,
                 repo=ALPHA, state_="OPEN", marker_hours=0, edited_days=None):
        self.world.marked.setdefault(repo, []).append({
            "number": number, "author": {"login": "app/example-app"},
            "body": "b\n<!-- inspector-key: ci:%s:K%d -->" % (repo, number)})
        self.world.status[(repo, number)] = status(
            labels, state=state_, created=at(created_days),
            edited=None if edited_days is None else at(edited_days))
        if marker_days is not None:
            self.world.comments[(repo, number)] = [bot_comment(
                PASS2, at(marker_days, marker_hours))]

    def test_expire_closes_after_14_days_only(self):
        self.proposal(20, marker_days=15)  # old marker: closed
        self.proposal(21, labels=("proposal-reviewed",), marker_days=13)  # recent: kept
        self.proposal(22, marker_days=None, created_days=15)  # no marker, old issue: closed
        self.proposal(23, marker_days=None, created_days=3)  # no marker, new issue: kept
        self.proposal(24, marker_days=14)  # exactly 14 days: closed
        self.proposal(25, labels=("proposal", "autonomous"), marker_days=40)  # in the pipeline
        self.proposal(26, labels=("proposal", "stalled"), marker_days=40)
        self.proposal(27, labels=("bug",), marker_days=40)  # not a proposal
        self.proposal(28, state_="CLOSED", marker_days=40)
        self.proposal(29, marker_days=14, marker_hours=-1)  # 13 days 23 hours: kept
        self.proposal(30, marker_days=14, repo=PIPELINE)  # the pipeline repo too
        state = State({"ci:%s:K20" % ALPHA: Record(
            kind="ci", project="alpha", repo=ALPHA, status="active", first_seen=SINCE,
            last_seen=SINCE, status_changed=SINCE, posted=True, issue="%s#20" % ALPHA),
            "cveissue:%s" % ALPHA: Record(
                kind="cveissue", project="alpha", repo=ALPHA, status="active", first_seen=SINCE,
                last_seen=SINCE, status_changed=SINCE, issue="%s#22" % ALPHA),
            "ci:%s:K21" % ALPHA: Record(
                kind="ci", project="alpha", repo=ALPHA, status="active", first_seen=SINCE,
                last_seen=SINCE, status_changed=SINCE, issue="%s#21" % ALPHA)})
        closed = weekly.expire(self.cfg, self.deps(), state, NOW)
        self.assertEqual(sorted(closed), sorted([
            "%s#20" % ALPHA, "%s#22" % ALPHA, "%s#24" % ALPHA, "%s#30" % PIPELINE]))
        self.assertEqual(sorted(self.world.closes),
                         sorted([(ALPHA, 20), (ALPHA, 22), (ALPHA, 24), (PIPELINE, 30)]))
        self.assertEqual(sorted(self.world.issue_comments),
                         sorted((r, n, EXPIRY_COMMENT) for r, n in self.world.closes))
        self.assertEqual(state.findings["ci:%s:K20" % ALPHA].status, "expired")
        self.assertEqual(state.findings["ci:%s:K20" % ALPHA].status_changed, NOW)
        self.assertEqual(state.findings["cveissue:%s" % ALPHA].status, "expired")
        self.assertEqual(state.findings["ci:%s:K21" % ALPHA].status, "active")

    def test_a_body_edit_restarts_the_expiry_window(self):
        # P11: an edited body waits for its re-review. The window counts from
        # the later of the latest review marker (the creation without one) and
        # the latest body edit.
        self.proposal(20, marker_days=15, edited_days=3)  # a change request: kept
        self.proposal(21, marker_days=15, edited_days=15)  # closed
        self.proposal(22, marker_days=None, created_days=20, edited_days=3)  # kept
        self.proposal(23, marker_days=20, edited_days=15)  # its re-review never came: closed
        self.proposal(24, marker_days=3, edited_days=15)  # reviewed after the edit: kept
        closed = weekly.expire(self.cfg, self.deps(), State(), NOW)
        self.assertEqual(sorted(closed), ["%s#21" % ALPHA, "%s#23" % ALPHA])
        self.assertEqual(sorted(n for _, n in self.world.closes), [21, 23])

    def test_a_marker_whose_time_cannot_be_read_is_skipped(self):
        # P23: the timed marker decides, and nothing raises.
        self.proposal(20, marker_days=15)  # closed: its 15-day-old marker decides
        self.proposal(21, marker_days=3)  # kept: its 3-day-old marker decides
        for number in (20, 21):
            self.world.comments[(ALPHA, number)].append(bot_comment(PASS2, "not a time"))
        self.assertEqual(weekly.expire(self.cfg, self.deps(), State(), NOW), ["%s#20" % ALPHA])

    def test_comment_names_the_configured_expiry_days(self):
        cfg = self.make_cfg(limits=Limits(lock_wait_seconds=1, proposal_expiry_days=5),
                            projects=self.cfg.projects)
        self.proposal(20, marker_days=6)
        self.proposal(21, marker_days=4)  # younger than 5 days: kept
        closed = weekly.expire(cfg, self.deps(), State(), NOW)
        self.assertEqual(closed, ["%s#20" % ALPHA])
        self.assertEqual([text for _, _, text in self.world.issue_comments], [expiry_comment(5)])
        self.assertIn("in 5 days", self.world.issue_comments[0][2])

    def test_expire_never_touches_pipeline_labeled_issues(self):
        for n, label in enumerate(("autonomous", "in-progress", "pending-review", "reviewing",
                                   "pending-dev", "stalled"), start=40):
            self.proposal(n, labels=("proposal-reviewed", label), marker_days=60)
        self.assertEqual(weekly.expire(self.cfg, self.deps(), State(), NOW), [])
        self.assertEqual(self.world.closes, [])

    def test_dry_run_expire_lists_and_changes_nothing(self):
        self.proposal(20, marker_days=15)
        state = State({"ci:%s:K20" % ALPHA: Record(
            kind="ci", project="alpha", repo=ALPHA, status="active", first_seen=SINCE,
            last_seen=SINCE, status_changed=SINCE, issue="%s#20" % ALPHA)})
        closed = weekly.expire(self.cfg, self.deps(), state, NOW, dry_run=True)
        self.assertEqual(closed, ["%s#20" % ALPHA])
        self.assertEqual(self.world.closes, [])
        self.assertFalse([c for c in self.world.calls if c["argv"][1:3] == ["issue", "comment"]])
        self.assertEqual(state.findings["ci:%s:K20" % ALPHA].status, "active")

    def test_one_failing_repo_or_issue_does_not_stop_the_rest(self):
        self.proposal(20, marker_days=15)
        self.proposal(21, marker_days=15)
        self.proposal(30, marker_days=15, repo=PIPELINE)
        self.world.fail.add((BETA, "marked"))
        del self.world.status[(ALPHA, 20)]  # issue_status fails for #20
        closed = weekly.expire(self.cfg, self.deps(), State(), NOW)
        self.assertEqual(sorted(closed), sorted(["%s#21" % ALPHA, "%s#30" % PIPELINE]))

    def test_failed_close_is_logged_and_not_recorded(self):
        self.proposal(20, marker_days=15)
        self.world.fail.add((ALPHA, "close"))
        state = State({"ci:%s:K20" % ALPHA: Record(
            kind="ci", project="alpha", repo=ALPHA, status="active", first_seen=SINCE,
            last_seen=SINCE, status_changed=SINCE, issue="%s#20" % ALPHA)})
        self.assertEqual(weekly.expire(self.cfg, self.deps(), state, NOW), [])
        self.assertEqual(state.findings["ci:%s:K20" % ALPHA].status, "active")
        self.assertEqual(self.world.issue_comments, [])  # no comment claims the expiry

    def k20_state(self):
        return State({"ci:%s:K20" % ALPHA: Record(
            kind="ci", project="alpha", repo=ALPHA, status="active", first_seen=SINCE,
            last_seen=SINCE, status_changed=SINCE, issue="%s#20" % ALPHA)})

    def status_reads(self, number):
        return [c for c in self.world.calls if c["argv"][:3] == ["gh", "api", "graphql"]
                and "number=%d" % number in c["argv"]]

    def test_the_status_is_read_again_right_before_the_close(self):
        # P8: the owner may approve the proposal (proposal-reviewed becomes
        # autonomous), edit its body or close it while expiry reads its review
        # comments. The fresh status is judged as the first one was.
        first = status(("proposal-reviewed",), created=at(30))
        fresh = {"approved": status(("autonomous",), created=at(30)),
                 "edited": status(("proposal-reviewed",), created=at(30), edited=at(1)),
                 "closed": status(("proposal-reviewed",), state="CLOSED", created=at(30))}
        for name, second in fresh.items():
            with self.subTest(fresh=name):
                self.world.calls.clear()
                self.world.marked.clear()
                self.proposal(20, labels=("proposal-reviewed",), marker_days=15)
                self.world.status[(ALPHA, 20)] = [first, second]
                state = self.k20_state()
                self.assertEqual(weekly.expire(self.cfg, self.deps(), state, NOW), [])
                self.assertEqual(len(self.status_reads(20)), 2)
                self.assertEqual((self.world.closes, self.world.issue_comments), ([], []))
                self.assertEqual(state.findings["ci:%s:K20" % ALPHA].status, "active")

    def test_the_issue_is_closed_before_the_expiry_comment(self):
        # P8: a comment never claims an expiry that did not happen.
        self.proposal(20, marker_days=15)
        weekly.expire(self.cfg, self.deps(), State(), NOW)
        writes = [c["argv"][2] for c in self.world.calls
                  if c["argv"][:2] == ["gh", "issue"] and c["argv"][2] in ("close", "comment")]
        self.assertEqual(writes, ["close", "comment"])
        self.assertEqual(self.world.issue_comments, [(ALPHA, 20, EXPIRY_COMMENT)])

    def test_a_failed_comment_after_the_close_is_logged_and_still_expires(self):
        self.proposal(20, marker_days=15)
        self.world.fail.add((ALPHA, "issue comment"))
        state = self.k20_state()
        with self.assertLogs("inspector.weekly", "WARNING") as logged:
            closed = weekly.expire(self.cfg, self.deps(), state, NOW)
        self.assertEqual(closed, ["%s#20" % ALPHA])
        self.assertEqual(self.world.closes, [(ALPHA, 20)])
        self.assertEqual(state.findings["ci:%s:K20" % ALPHA].status, "expired")
        self.assertIn("%s#20 is closed; its expiry comment failed" % ALPHA,
                      "\n".join(logged.output))


class ReportFlowTests(WeeklyCase):
    def test_weekly_posts_root_and_details_reply(self):
        self.world.on_session = sessions(report_session(
            summary=("• 本周合并 3 个 PR", "• main CI 正常"), details=("细节一", "细节二"),
            capture=self.captured))
        self.assertEqual(self.run_weekly(), 0)
        self.assertEqual(len(self.posts), 2)
        root, reply = self.posts
        self.assertEqual(root["text"].split("\n"), ["周报 12-05 ~ 12-12", "• 本周合并 3 个 PR",
                                                      "• main CI 正常"])
        self.assertNotIn("thread_ts", root)
        self.assertEqual(reply["thread_ts"], "1700000000.000001")
        self.assertEqual(reply["text"], "细节一\n细节二")
        self.assertEqual(reply["channel"], "CEXAMPLE0001")
        run = self.runs()[0]
        self.assertEqual((run["job"], run["ok"], run["report"]), ("weekly", True, "model"))
        self.assertEqual((run["created"], run["sessions"], run["suggestions"], run["expired"]),
                         (0, 1, 0, 0))
        self.assertEqual(run["at"], NOW.isoformat())
        self.assertEqual(run["stuck"], [])

    def test_weekly_never_writes_last_success(self):
        self.run_weekly()
        self.assertFalse(os.path.exists(self.path("last-success")))

    def test_report_session_is_confined(self):
        self.run_weekly()
        sess = self.world.sessions[0]
        self.assertEqual(sess["tools"], "Read,Write")
        self.assertNotIn("GH_TOKEN", sess["env"])
        self.assertEqual(sess["add_dirs"], [])
        work = os.path.dirname(sess["cwd"])
        self.assertEqual(sess["cwd"], os.path.join(work, "report"))
        self.assertEqual(sess["guard_path"], os.path.join(work, "guard-report.json"))
        self.assertEqual(sess["guard"], {
            "write_dirs": [sess["cwd"]], "write_repos": [], "public_repos": [BETA, PIPELINE],
            "deny_patterns": PRIVATE_PATTERNS, "allowed_labels": [], "dry_run": False})
        self.assertEqual(self.world.metrics_mode, "0o600")
        prompt = sess["argv"][sess["argv"].index("-p") + 1]
        self.assertIn(sess["cwd"], prompt)
        self.assertNotIn("$workdir", prompt)

    def test_metrics_json_is_what_the_session_reads(self):
        self.run_weekly()
        metrics = self.captured[0]
        self.assertEqual([p["id"] for p in metrics["projects"]], ["alpha", "beta"])
        self.assertEqual(metrics["expired_now"], [])

    def test_the_summary_keeps_eight_lines_and_the_root_moves_the_rest(self):
        summary = ["s%d" % i for i in range(12)]
        self.world.on_session = sessions(report_session(summary=summary, details=("d1",)))
        self.run_weekly()
        root, reply = self.posts
        self.assertEqual(root["text"].split("\n"), ["周报 12-05 ~ 12-12"] + summary[:8])
        self.assertEqual(reply["text"], "d1")

    def test_overflowing_root_moves_summary_lines_to_the_details_reply(self):
        summary = ["s%d" % i for i in range(8)]
        suggestions = [suggestion("a-one", title="一"), suggestion("a-two", title="二"),
                       suggestion("a-three", title="三")]
        self.world.on_session = sessions(report_session(
            summary=summary, details=("d1",), suggestions=suggestions))
        self.run_weekly()
        root = self.posts[0]["text"].split("\n")
        self.assertEqual(len(root), 10)  # limit
        moved_count = 8 - (len(root) - 1 - 3 - 1)  # header, suggestions, footer
        self.assertGreater(moved_count, 0)
        reply = self.posts[-1]["text"].split("\n")
        self.assertEqual(reply[:moved_count], summary[8 - moved_count:])
        self.assertEqual(reply[-1], "d1")

    def test_weekly_model_failure_posts_fallback_summary(self):
        self.world.session_rc = 1
        self.world.merged[ALPHA] = [merged_pr(1), merged_pr(2)]
        self.assertEqual(self.run_weekly(), 0)
        root = self.posts[0]["text"].split("\n")
        self.assertEqual(root[0], "周报 12-05 ~ 12-12")
        self.assertIn("• alpha：合并 2 个 PR", root[1])
        self.assertTrue(any(line.startswith("• beta：") for line in root))
        self.assertTrue(any(line.startswith("• 主机：磁盘") for line in root))
        self.assertTrue(any(line.startswith("• 本周 daily：") for line in root))
        self.assertEqual(root[-1], "周报生成失败（模型）")
        self.assertLessEqual(len(root), 10)
        self.assertEqual(len(self.posts), 1)  # nothing moved, nothing to detail
        self.assertEqual(self.runs()[0]["report"], "fallback")
        self.assertTrue(self.runs()[0]["ok"])

    def test_a_missing_configured_metrics_file_is_named_in_the_fallback_summary(self):
        os.unlink(self.metrics_file)
        self.world.session_rc = 1
        self.assertEqual(self.run_weekly(), 0)
        root = self.posts[0]["text"].split("\n")
        alpha = next(line for line in root if line.startswith("• alpha："))
        self.assertTrue(alpha.endswith("；数据读取失败：指标文件"), alpha)
        beta = next(line for line in root if line.startswith("• beta："))
        self.assertNotIn("数据读取失败", beta)  # beta configures no metrics file

    def test_no_summary_section_is_a_model_failure(self):
        for text in ("no sections at all", "## 摘要\n\n\n## 细节\nx\n", "## 细节\nonly details\n"):
            self.posts.clear()

            def hook(world, sess, text=text):
                with open(os.path.join(sess["cwd"], "report.md"), "w", encoding="utf-8") as fh:
                    fh.write(text)

            self.world.on_session = sessions(hook)
            self.assertEqual(self.run_weekly(), 0)
            self.assertEqual(self.runs()[-1]["report"], "fallback", text)
            self.assertEqual(self.posts[0]["text"].split("\n")[-1], "周报生成失败（模型）")

    def test_missing_report_file_is_a_model_failure(self):
        self.world.on_session = sessions(report_session(with_report=False))
        self.run_weekly()
        self.assertEqual(self.runs()[0]["report"], "fallback")

    def test_session_setup_failure_is_a_model_failure(self):
        with mock.patch.dict(os.environ, {"HOME": "/"}):  # session._check_home refuses it
            self.assertEqual(self.run_weekly(), 0)
        self.assertEqual(self.world.sessions, [])
        self.assertEqual(self.runs()[0]["report"], "fallback")
        self.assertIn("周报生成失败（模型）", self.posts[0]["text"])

    def test_timed_out_session_is_a_model_failure_even_with_files(self):
        self.world.session_rc = 124
        self.run_weekly()
        self.assertEqual(self.runs()[0]["report"], "fallback")

    def test_token_failure_exits_1_before_any_collection(self):
        self.world.slack_token_ok = False
        self.assertEqual(self.run_weekly(), 1)
        self.assertEqual(self.posts, [])
        self.assertEqual(self.world.count("gh"), 0)
        self.assertEqual((self.runs()[0]["ok"], self.runs()[0]["stage"]), (False, "token"))

    def test_failed_post_exits_1_but_keeps_the_expiry_marks(self):
        self.world.marked[ALPHA] = [{"number": 20, "author": {"login": "app/example-app"},
                                     "body": "b\n<!-- inspector-key: ci:%s:K20 -->" % ALPHA}]
        self.world.status[(ALPHA, 20)] = status(("proposal",), created=at(30))
        StateStore(self.state_dir).save(State({"ci:%s:K20" % ALPHA: Record(
            kind="ci", project="alpha", repo=ALPHA, status="active", first_seen=SINCE,
            last_seen=SINCE, status_changed=SINCE, issue="%s#20" % ALPHA)}))
        self.post_fails = True
        self.assertEqual(self.run_weekly(), 1)
        self.assertEqual(self.state().findings["ci:%s:K20" % ALPHA].status, "expired")
        self.assertEqual(self.world.closes, [(ALPHA, 20)])
        self.assertFalse(self.runs()[-1]["ok"])
        self.assertEqual(self.runs()[-1]["stage"], "post")
        self.assertEqual(len(os.listdir(self.path("work"))), 1)  # kept after a failure

    def test_second_run_waits_for_lock_then_exits_75(self):
        cfg = self.make_cfg(limits=Limits(lock_wait_seconds=0.2), projects=self.cfg.projects)
        with StateStore(self.state_dir).lock(5):
            self.assertEqual(self.run_weekly(cfg=cfg), 75)
        self.assertEqual(self.world.calls, [])

    def test_work_directory_is_removed_after_success_and_old_ones_pruned(self):
        work = self.path("work")
        for name in ("20261201T000000Z", "20261211T000000Z", "notes"):
            os.makedirs(os.path.join(work, name))
        self.run_weekly()
        self.assertEqual(sorted(os.listdir(work)), ["20261211T000000Z", "notes"])

    def test_expiry_is_announced_in_the_metrics(self):
        self.world.marked[ALPHA] = [{"number": 20, "author": {"login": "app/example-app"},
                                     "body": "b\n<!-- inspector-key: ci:%s:K20 -->" % ALPHA}]
        self.world.status[(ALPHA, 20)] = status(("proposal",), created=at(30))
        self.run_weekly()
        self.assertEqual(self.captured[0]["expired_now"], ["%s#20" % ALPHA])
        self.assertEqual(self.runs()[0]["expired"], 1)
        self.assertEqual(self.world.issue_comments, [(ALPHA, 20, EXPIRY_COMMENT)])

    def test_stuck_keys_are_listed_then_cleared(self):
        key = "ci:%s:CI" % ALPHA
        StateStore(self.state_dir).save(State(attempts={key: 2, "other": 1}))
        self.run_weekly()
        self.assertEqual(self.captured[0]["stuck"], [key])
        self.assertEqual(self.state().attempts, {})  # R39b: every count is cleared
        self.assertEqual(self.runs()[0]["stuck"], [key])

    def test_dry_run_leaves_every_attempt_count(self):
        key = "ci:%s:CI" % ALPHA
        StateStore(self.state_dir).save(State(attempts={key: 2, "other": 1}))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.run_weekly(dry_run=True), 0)
        self.assertEqual(self.state().attempts, {key: 2, "other": 1})

    def test_dry_run_prints_root_expiry_and_metrics_and_changes_nothing(self):
        key = "ci:%s:CI" % ALPHA
        StateStore(self.state_dir).save(State(attempts={key: 2}))
        with open(self.path("state.json"), encoding="utf-8") as fh:
            before = fh.read()
        self.world.marked[ALPHA] = [{"number": 20, "author": {"login": "app/example-app"},
                                     "body": "b\n<!-- inspector-key: ci:%s:K20 -->" % ALPHA}]
        self.world.status[(ALPHA, 20)] = status(("proposal",), created=at(30))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.run_weekly(dry_run=True), 0)
        root, refs, metrics_text = out.getvalue().split("\n---\n")
        self.assertTrue(root.startswith("周报 12-05 ~ 12-12\n• alpha："))
        self.assertNotIn("周报生成失败", root)
        self.assertEqual(refs.strip(), "%s#20" % ALPHA)
        metrics = json.loads(metrics_text)
        self.assertEqual(metrics["stuck"], [key])
        self.assertEqual(metrics["expired_now"], [])
        self.assertEqual(self.world.sessions, [])
        self.assertEqual(self.world.closes, [])
        self.assertEqual(self.world.count("aws"), 0)
        self.assertEqual(self.posts, [])
        with open(self.path("state.json"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), before)  # attempts left alone
        self.assertFalse(os.path.exists(self.path("runs.jsonl")))
        self.assertFalse(os.path.exists(self.path("work")))
        self.assertFalse(any(c["argv"][1:3] == ["issue", "edit"] for c in self.world.calls))

    def test_weekly_log_handlers_mask_registered_secrets(self):
        root = logging.getLogger("inspector")
        before = list(root.handlers)
        self.addCleanup(lambda: [root.removeHandler(h) or h.close()
                                 for h in list(root.handlers) if h not in before])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            weekly.configure_logging(self.cfg, dry_run=False)
        added = [h for h in root.handlers if h not in before]
        self.assertEqual(len(added), 2)
        for handler in added:
            self.assertTrue(any(isinstance(f, slack.Redactor) for f in handler.filters))
        slack.register_secret(SLACK_TOKEN)
        logging.getLogger("inspector.weekly").warning("leak %s", SLACK_TOKEN)
        self.assertNotIn(SLACK_TOKEN, err.getvalue())
        self.assertEqual(weekly.log_path(self.cfg), self.path("logs/weekly.log"))
        with open(weekly.log_path(self.cfg), encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("leak ***", content)
        self.assertNotIn(SLACK_TOKEN, content)

    def test_cli_weekly_runs_the_weekly_flow(self):
        path = os.path.join(self.tmp, "cfg.json")
        with open(os.path.join(os.path.dirname(os.path.abspath(cli.__file__)),
                               "inspector.example.json"), encoding="utf-8") as fh:
            data = with_review_files(json.load(fh), self.tmp)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        with mock.patch.object(weekly, "configure_logging") as logs, \
                mock.patch.object(weekly, "run_weekly", return_value=0) as run:
            self.assertEqual(cli.main(["weekly", "--config", path, "--dry-run"]), 0)
        logs.assert_called_once()
        self.assertTrue(run.call_args.args[3])
        self.assertIsInstance(run.call_args.args[1], Deps)
        self.assertIsNotNone(run.call_args.args[2].tzinfo)


class SuggestionTests(WeeklyCase):
    def use(self, suggestions=None, raw=None, create=None, **kw):
        kw.setdefault("details", ())
        self.world.on_session = sessions(
            report_session(suggestions=suggestions, raw=raw, capture=self.captured, **kw),
            create or drafts_issue())

    def test_suggestions_capped_at_3_and_config_ones_not_proposed(self):
        self.use([suggestion("one", title="一"), suggestion("cfg", kind="config", title="只改配置"),
                  suggestion("two", title="二", repo=BETA), suggestion("three", title="三"),
                  suggestion("four", title="四"), suggestion("five", title="五")])
        self.assertEqual(self.run_weekly(), 0)
        # the first three are kept: one, cfg, two; the config one is never proposed
        creates = [s for s in self.world.sessions if s["input"] is not None]
        self.assertEqual(sorted(s["input"]["key"] for s in creates), sorted([
            "suggestion:%s:one" % ALPHA, "suggestion:%s:two" % BETA]))
        text = self.posts[0]["text"]
        self.assertIn("• 建议：一 → 提案 <https://github.com/%s/issues/" % ALPHA, text)
        self.assertIn("• 建议（只改本机配置）：只改配置", text)
        self.assertIn("• 建议：二 → 提案 <https://github.com/%s/issues/" % BETA, text)
        self.assertNotIn("三", text)
        self.assertNotIn("四", text)
        self.assertIn("回 OK 加 autonomous", text)
        self.assertEqual(self.runs()[0]["suggestions"], 3)
        self.assertEqual(self.runs()[0]["created"], 2)

    def test_a_public_suggestion_whose_slug_names_a_private_project_is_not_proposed(self):
        self.use([suggestion("retry-cap-for-alpha", repo=BETA, title="调整重试上限",
                             rationale="Retries are capped too low.")])
        self.assertEqual(self.run_weekly(), 0)
        self.assertEqual([s for s in self.world.sessions if s["input"] is not None], [])
        self.assertNotIn("提案", self.posts[0]["text"].split("• 建议：")[1].split("\n")[0])

    def test_a_declined_key_is_dropped_whatever_its_text(self):
        old = NOW - datetime.timedelta(days=20)
        StateStore(self.state_dir).save(State({
            "suggestion:%s:no" % BETA: Record(
                kind="suggestion", project="beta", repo=BETA, status="declined", first_seen=old,
                last_seen=old, status_changed=old, issue="%s#9" % BETA, title="拒了")}))
        self.use([suggestion("no", repo=BETA, title="被拒的", rationale="Like %s did." % ALPHA)])
        self.run_weekly()
        self.assertNotIn("被拒的", self.posts[0]["text"])

    def test_the_summary_lines_beyond_the_limit_are_logged(self):
        lines = ["line %d" % i for i in range(weekly.SUMMARY_MAX + 2)]
        with self.assertLogs("inspector.weekly", "WARNING") as logs:
            report = weekly.parse_report("## 摘要\n" + "\n".join(lines) + "\n")
        self.assertEqual(report[0], lines[:weekly.SUMMARY_MAX])
        joined = "\n".join(logs.output)
        for dropped in lines[weekly.SUMMARY_MAX:]:
            self.assertIn(dropped, joined)
        self.assertNotIn(lines[0] + "\n", joined)

    def test_a_created_suggestion_is_recorded_and_threaded(self):
        self.use([suggestion("one", title="一", rationale="Evidence and effect.")])
        self.run_weekly()
        sess = next(s for s in self.world.sessions if s["input"] is not None)
        finding = sess["input"]["findings"][0]
        self.assertEqual((finding["kind"], finding["key"], finding["detail"], finding["title"]),
                         ("suggestion", "suggestion:%s:one" % ALPHA, "Evidence and effect.", "一"))
        self.assertEqual(sess["input"]["action"], "create")
        self.assertTrue(sess["env"].get("GH_TOKEN") == GH_TOKEN, "the session gets the first token")
        self.assertEqual(sess["guard"]["write_repos"], [])
        self.assertEqual(sess["guard"]["allowed_labels"], [])
        state = self.state()
        rec = state.findings["suggestion:%s:one" % ALPHA]
        self.assertEqual((rec.kind, rec.issue, rec.project), ("suggestion", "%s#77" % ALPHA, "alpha"))
        self.assertEqual(state.created_today(NOW, "UTC"), 1)
        self.assertEqual(state.threads["%s#77" % ALPHA], "1700000000.000001")
        self.assertEqual([c[:3] for c in self.world.created], [(ALPHA, 77, DRAFT_TITLE)])
        self.assertEqual([e[1:] for e in self.world.edits],
                         [(ALPHA, 77, ["proposal-reviewed"], ["proposal"])])

    def test_public_suggestion_naming_a_private_repo_is_not_proposed(self):
        self.use([suggestion("leak", repo=BETA, title="跟进 alpha",
                             rationale="Mirror what %s did last week." % ALPHA)])
        with self.assertLogs("inspector.weekly", "WARNING") as logs:
            self.assertEqual(self.run_weekly(), 0)
        self.assertEqual([s for s in self.world.sessions if s["input"] is not None], [])
        self.assertNotIn("suggestion:%s:leak" % BETA, self.state().findings)
        text = self.posts[0]["text"]
        self.assertIn("• 建议：跟进 alpha", text)
        self.assertNotIn("提案", text.split("• 建议：")[1].split("\n")[0])
        joined = "\n".join(logs.output)
        self.assertNotIn("Mirror", joined)
        self.assertNotIn(ALPHA, joined)

    def test_the_same_text_on_a_private_repo_is_proposed(self):
        self.use([suggestion("ok", repo=ALPHA, title="跟进 alpha",
                             rationale="Mirror what %s did last week." % ALPHA)])
        self.run_weekly()
        self.assertEqual(len([s for s in self.world.sessions if s["input"] is not None]), 1)
        self.assertIn("suggestion:%s:ok" % ALPHA, self.state().findings)

    def test_private_names_are_matched_next_to_chinese_text(self):
        from inspector import guard, proposal_flow
        patterns = proposal_flow.private_patterns(self.cfg)
        for text in ("Retries rose in alpha.", "the alpha-style cap", "retry-cap-for-alpha",
                     "x.alpha", "alpha_mode", "跟进alpha", "alpha的问题", "see alpha now"):
            self.assertIsNotNone(guard.scan_public(text, patterns), text)
        for text in ("alphabet", "alpha2", "betaalpha"):
            self.assertIsNone(guard.scan_public(text, patterns), text)

    def test_public_suggestion_with_a_name_next_to_chinese_is_not_proposed(self):
        self.use([suggestion("cjk", repo=BETA, title="跟进", rationale="参考跟进alpha的做法。")])
        self.assertEqual(self.run_weekly(), 0)
        self.assertEqual([s for s in self.world.sessions if s["input"] is not None], [])
        self.assertNotIn("suggestion:%s:cjk" % BETA, self.state().findings)

    def test_private_patterns_cover_projects_and_a_private_pipeline_repo(self):
        from inspector import proposal_flow
        from inspector.config import PipelineRepo
        import dataclasses
        cfg = self.cfg
        self.assertEqual(proposal_flow.private_patterns(cfg), PRIVATE_PATTERNS)
        cfg = dataclasses.replace(cfg, pipeline_repo=PipelineRepo(repo=PIPELINE, public=False))
        self.assertEqual(proposal_flow.private_patterns(cfg)[3:], [
            r"example\-org/pipeline", r"(?<![A-Za-z0-9])pipeline(?![A-Za-z0-9])"])

    def test_pipeline_repo_suggestion_uses_a_downloaded_source(self):
        self.use([suggestion("ci-speed", repo=PIPELINE, title="流水线提速")])
        self.run_weekly()
        sess = next(s for s in self.world.sessions if s["input"] is not None)
        self.assertEqual(sess["input"]["repo"], PIPELINE)
        self.assertTrue(sess["input"]["public"])
        self.assertEqual(sess["add_dirs"], [sess["input"]["code_dir"]])
        self.assertIn("/fetched/", sess["input"]["code_dir"])
        self.assertTrue(sess["input"]["code_dir"].endswith("/src/pipeline-main"))
        rec = self.state().findings["suggestion:%s:ci-speed" % PIPELINE]
        self.assertEqual(rec.project, PIPELINE)

    def test_unknown_repo_suggestion_is_shown_without_a_proposal(self):
        self.use([suggestion("x", repo="example-org/unknown", title="别处")])
        self.run_weekly()
        self.assertEqual(self.world.count("cc"), 1)  # the report session only
        self.assertIn("• 建议：别处", self.posts[0]["text"])
        self.assertNotIn("提案", self.posts[0]["text"])

    def test_declined_or_expired_key_is_not_proposed_or_shown(self):
        old = NOW - datetime.timedelta(days=20)
        StateStore(self.state_dir).save(State({
            "suggestion:%s:no" % ALPHA: Record(
                kind="suggestion", project="alpha", repo=ALPHA, status="declined", first_seen=old,
                last_seen=old, status_changed=old, issue="%s#9" % ALPHA, title="拒了"),
            "suggestion:%s:late" % ALPHA: Record(
                kind="suggestion", project="alpha", repo=ALPHA, status="expired", first_seen=old,
                last_seen=old, status_changed=old, issue="%s#8" % ALPHA, title="过期")}))
        self.use([suggestion("no", title="被拒的"), suggestion("late", title="过期的"),
                  suggestion("fresh", title="新的")])
        self.run_weekly()
        creates = [s["input"]["key"] for s in self.world.sessions if s["input"] is not None]
        self.assertEqual(creates, ["suggestion:%s:fresh" % ALPHA])
        self.assertNotIn("被拒的", self.posts[0]["text"])
        self.assertNotIn("过期的", self.posts[0]["text"])
        self.assertIn("新的", self.posts[0]["text"])

    def test_an_existing_open_suggestion_is_linked_not_created_again(self):
        self.world.marked[ALPHA] = [{"number": 55, "author": {"login": "app/example-app"},
                                     "body": "b\n<!-- inspector-key: suggestion:%s:one -->" % ALPHA}]
        self.use([suggestion("one", title="一")])
        self.run_weekly()
        self.assertEqual(self.world.count("cc"), 1)
        self.assertIn("<https://github.com/%s/issues/55|#55>" % ALPHA, self.posts[0]["text"])
        self.assertEqual(self.state().findings["suggestion:%s:one" % ALPHA].issue, "%s#55" % ALPHA)

    def test_cap_is_shared_with_the_daily_run(self):
        StateStore(self.state_dir).save(State(created={"2026-12-12": 2}))
        self.use([suggestion("one", title="一"), suggestion("two", title="二"),
                  suggestion("three", title="三")])
        self.run_weekly()
        creates = [s["input"]["key"] for s in self.world.sessions if s["input"] is not None]
        self.assertEqual(creates, ["suggestion:%s:one" % ALPHA])
        text = self.posts[0]["text"]
        self.assertIn("• 建议：二 → 今天已达新建上限，没有建提案", text)
        self.assertIn("• 建议：三 → 今天已达新建上限，没有建提案", text)
        self.assertEqual(self.state().created_today(NOW, "UTC"), 3)

    def test_invalid_suggestions_json_entries_are_dropped(self):
        long_title = "题" * 201
        self.use([
            suggestion("good", title="好"),
            suggestion("good", title="重复"),  # same repo and slug
            suggestion("Bad_Slug", title="坏 slug"),
            suggestion("x" * 41, title="长 slug"),
            suggestion("t", title=long_title),
            suggestion("e", title=""),
            dict(suggestion("k"), kind="other"),
            dict(suggestion("r"), repo=5),
            dict(suggestion("l"), rationale="r" * 4001),
            "not an object",
            suggestion("late", title="后面的")])
        self.run_weekly()
        creates = [s["input"]["key"] for s in self.world.sessions if s["input"] is not None]
        self.assertEqual(creates, ["suggestion:%s:good" % ALPHA, "suggestion:%s:late" % ALPHA])
        self.assertEqual(self.runs()[0]["suggestions"], 2)

    def test_missing_or_invalid_suggestions_json_still_counts_as_success(self):
        for raw in (None, "{not json", '{"a": 1}'):
            self.posts.clear()
            self.use(suggestions=None, raw=raw)
            self.assertEqual(self.run_weekly(), 0)
            self.assertEqual(self.runs()[-1]["report"], "model")
            self.assertEqual(self.runs()[-1]["suggestions"], 0)
            self.assertEqual(self.posts[0]["text"].split("\n")[0], "周报 12-05 ~ 12-12")

    def test_private_suggestion_runs_first_and_private_files_are_gone_before_public_ones(self):
        seen = []

        def create(world, sess):
            work = os.path.dirname(sess["cwd"])
            fetched = [d for d, _, _ in os.walk(os.path.join(work, "fetched"))]
            seen.append((sess["input"]["repo"],
                         os.path.isfile(os.path.join(work, "report", "metrics.json")),
                         os.path.exists(os.path.join(work, "guard-report.json")),
                         any(d.endswith("alpha-main") for d in fetched),
                         any(d.endswith("beta-main") for d in fetched),
                         os.path.exists(os.path.join(work, "session-0")),
                         os.path.exists(os.path.join(work, "guard-0.json"))))
            drafts_issue()(world, sess)

        self.world.on_session = sessions(
            report_session(suggestions=[suggestion("pub", repo=BETA, title="公开的"),
                                        suggestion("priv", repo=ALPHA, title="私有的")]), create)
        self.assertEqual(self.run_weekly(), 0)
        self.assertEqual([s[0] for s in seen], [ALPHA, BETA])  # the private repo first
        # the private session still has the report files, both sources and its own files
        self.assertEqual(seen[0][1:], (True, True, True, True, True, True))
        # the public one has only its own source: the private tree, the report workdir
        # (with metrics.json), the guard config and the earlier session's files are gone
        self.assertEqual(seen[1][1:], (False, False, False, True, False, False))

    def test_failed_private_cleanup_stops_public_sessions(self):
        self.use([suggestion("pub", repo=BETA, title="公开的"),
                  suggestion("priv", repo=ALPHA, title="私有的")])

        def refuse(path, **kw):
            if not kw.get("ignore_errors"):
                raise OSError("busy")

        with mock.patch.object(proposal_flow.shutil, "rmtree", side_effect=refuse):
            self.assertEqual(self.run_weekly(), 0)
        self.assertEqual([s["input"]["repo"] for s in self.world.sessions
                          if s["input"] is not None], [ALPHA])
        self.assertIn("提案会话没有运行：cleanup", self.posts[0]["text"])
        self.assertEqual(self.state().attempts, {})
        self.assertEqual(self.runs()[0]["session_error"], "cleanup")

    def test_work_directory_with_private_files_is_removed_when_no_public_session_runs(self):
        self.use([suggestion("priv", repo=ALPHA, title="私有的")])
        self.run_weekly()
        self.assertEqual(os.listdir(self.path("work")), [])  # removed with the whole work dir

    def test_unreadable_marked_issues_show_the_suggestion_without_a_proposal(self):
        self.world.fail.add((ALPHA, "marked"))
        self.use([suggestion("one", title="一")])
        self.run_weekly()
        self.assertEqual(self.world.count("cc"), 1)
        self.assertEqual(self.state().attempts, {})
        self.assertIn("• 建议：一", self.posts[0]["text"])
        self.assertNotIn("提案", self.posts[0]["text"])

    def test_mint_failure_stops_the_sessions_and_says_so(self):
        self.world.mint_ok = False
        self.use([suggestion("one", title="一")])
        self.assertEqual(self.run_weekly(), 0)
        self.assertIn("提案会话没有运行：token_mint_failed", self.posts[0]["text"])
        self.assertEqual(self.state().attempts, {})

    def test_a_repo_without_a_downloadable_source_is_skipped_with_a_line(self):
        self.world.fail.add((ALPHA, "tarball"))
        self.use([suggestion("one", title="一")])
        self.assertEqual(self.run_weekly(), 0)
        self.assertEqual(self.world.count("cc"), 1)
        self.assertEqual(self.state().attempts, {})
        text = self.posts[0]["text"]
        self.assertIn("• %s 数据读取失败：源码下载（详见日志）" % ALPHA, text)
        self.assertIn("• 建议：一", text)

    def test_suggestion_review_failed(self):
        self.use([suggestion("one", title="一")], create=drafts_issue(rounds=("fail", "fail")))
        self.assertEqual(self.run_weekly(), 0)
        text = self.posts[0]["text"]
        self.assertIn("• 建议：一 → 没建：「%s」卡在 team review，要点见线程" % DRAFT_TITLE, text)
        self.assertNotIn("之后的周报可能再次建议", text)  # not turned into create-failed
        self.assertEqual(self.world.github_writes(), [])
        self.assertIn("suggestion:%s:one" % ALPHA, self.state().review_failures)
        self.assertEqual(self.state().attempts, {})

    def test_review_note_in_weekly_thread(self):
        self.use([suggestion("one", title="一")], create=drafts_issue(rounds=("fail", "fail")),
                 details=("细节一",))
        self.assertEqual(self.run_weekly(), 0)
        self.assertEqual(len(self.posts), 3)
        root_ts = "1700000000.000001"
        self.assertNotIn("thread_ts", self.posts[0])
        self.assertIn("细节一", self.posts[1]["text"])
        self.assertEqual(self.posts[1]["thread_ts"], root_ts)
        note = self.posts[2]
        self.assertEqual(note["thread_ts"], root_ts)
        self.assertTrue(note["text"].startswith("「%s」没建：" % DRAFT_TITLE), note["text"])
        self.assertIn("• ", note["text"])

    def test_waiting_suggestion_not_proposed(self):
        day = datetime.timedelta(days=1)
        self.use([suggestion("one", title="一")], create=drafts_issue(rounds=("fail", "fail")))
        self.assertEqual(self.run_weekly(), 0)
        self.assertEqual(self.world.count("cc"), 2)  # the report and the proposal
        self.posts.clear()
        # six days later the suggestion is shown, without a proposal or a note
        self.assertEqual(self.run_weekly(now=NOW + 6 * day), 0)
        self.assertEqual(self.world.count("cc"), 3)  # only the report
        self.assertIn("• 建议：一", self.posts[0]["text"])
        self.assertNotIn("提案", self.posts[0]["text"])
        self.assertNotIn("没建", self.posts[0]["text"])
        self.assertEqual(len(self.posts), 1)
        # seven days later it is tried again
        self.assertEqual(self.run_weekly(now=NOW + 7 * day), 0)
        self.assertEqual(self.world.count("cc"), 5)

    def test_new_suggestion_closed_after_failed_review_comment_says_who_may_suggest_it_again(self):
        # C13, S5l: the new issue is closed because its review comment could
        # not be posted. The daily job does not propose a weekly suggestion
        # again, a later weekly report may, and the comment says both.
        self.use([suggestion("one", title="一")])
        self.world.fail_comment = True  # the App's comments fail; the host's go through
        self.assertEqual(self.run_weekly(), 0)
        self.assertEqual(self.world.closes, [(ALPHA, 77)])
        (_, _, text), = self.world.issue_comments
        self.assertIn("The daily job does not propose a weekly suggestion again; a later weekly "
                      "report may suggest it again, through review.", text)
        self.assertIn("To go ahead with it now, reopen it and replace its proposal label with "
                      "autonomous.", text)
        self.assertIn("提案未建成，之后的周报可能再次建议", self.posts[0]["text"])

    def test_failed_creation_is_counted_and_the_weekly_reset_clears_it(self):
        self.use([suggestion("one", title="一")], create=lambda w, s: None)
        key = "suggestion:%s:one" % ALPHA
        self.run_weekly()
        self.assertIn("提案未建成，之后的周报可能再次建议", self.posts[0]["text"])
        self.assertNotIn("明天重试", self.posts[0]["text"])
        self.assertEqual(self.state().attempts, {key: 1})
        self.posts.clear()
        self.run_weekly()  # R39b: the reset clears the count before the new try
        self.assertIn("提案未建成，之后的周报可能再次建议", self.posts[0]["text"])
        self.assertEqual(self.state().attempts, {key: 1})
        StateStore(self.state_dir).save(State(attempts={key: 2}))
        self.posts.clear()
        self.run_weekly()  # stuck: listed, cleared, and given its tries again
        self.assertEqual(self.captured[-1]["stuck"], [key])
        self.assertIn("提案未建成，之后的周报可能再次建议", self.posts[0]["text"])
        self.assertNotIn("两次没建成", self.posts[0]["text"])
        self.assertEqual(self.state().attempts, {key: 1})


if __name__ == "__main__":
    unittest.main()
