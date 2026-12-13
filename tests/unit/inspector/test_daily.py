import contextlib
import dataclasses
import datetime
import io
import json
import logging
import os
import unittest
from unittest import mock

from inspector import cli, daily, proposal_flow, proposals, slack
from inspector.model import Finding, Limits
from inspector.runner import Deps
from inspector.state import Record, State, StateStore
from world import (ALPHA, BETA, GH_TOKEN, HERE, NOW, PASS2, PIPELINE, PRIVATE_PATTERNS, SLACK_TOKEN,
                   JobCase, bot_comment, ci_run, creates_issue, owner_comment, stalled_issue,
                   status)


class DailyCase(JobCase):
    def run_daily(self, now=NOW, dry_run=False, cfg=None):
        deps = Deps(self.world, self.http_post, lambda: now)
        return daily.run_daily(cfg or self.cfg, deps, now, dry_run)


def two_advisories():
    """An osv-scanner report with two critical advisories, in this order:
    CVE-2099-0011 (lib-one), then CVE-2099-0012 (lib-two)."""
    def package(name, ghsa, cve):
        return {"package": {"name": name, "version": "1.0.0", "ecosystem": "npm"},
                "vulnerabilities": [{"id": ghsa, "aliases": [cve]}],
                "groups": [{"ids": [ghsa], "aliases": [cve], "max_severity": "9.8"}]}
    return {"results": [{"source": {"path": "package-lock.json"}, "packages": [
        package("lib-one", "GHSA-1111-2222-3333", "CVE-2099-0011"),
        package("lib-two", "GHSA-4444-5555-6666", "CVE-2099-0012")]}]}


class BasicRunTests(DailyCase):
    def test_first_run_posts_stalled_with_reason(self):
        self.world.issues[ALPHA] = [stalled_issue(ALPHA)]
        self.world.comments[(ALPHA, 5)] = [owner_comment("Review loop exhausted")]
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(len(self.posts), 1)
        text = self.posts[0]["text"]
        self.assertIn("#5", text)
        self.assertIn("Review loop exhausted", text)
        self.assertEqual(self.posts[0]["channel"], "CEXAMPLE0001")
        self.assertNotIn("thread_ts", self.posts[0])
        self.assertTrue(os.path.exists(self.path("last-success")))
        self.assertTrue(self.state().findings["stalled:%s#5" % ALPHA].posted)
        self.assertEqual(len(self.runs()), 1)
        self.assertTrue(self.runs()[0]["ok"])
        self.assertEqual(self.world.count("cc"), 0)
        self.assertEqual(os.listdir(self.path("work")), [])  # this run's work dir is gone

    def test_second_run_is_silent(self):
        self.world.issues[ALPHA] = [stalled_issue(ALPHA)]
        self.run_daily()
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.world.count("cc"), 0)
        self.assertEqual(len(self.runs()), 2)

    def test_no_findings_no_model_no_message(self):
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(self.posts, [])
        self.assertEqual(self.world.count("cc"), 0)
        self.assertEqual(self.world.count("bash"), 0)
        self.assertTrue(os.path.exists(self.path("last-success")))

    def test_one_repo_failure_reports_and_continues(self):
        self.world.issues[ALPHA] = [stalled_issue(ALPHA)]
        self.run_daily()
        self.posts.clear()
        self.world.fail.add((ALPHA, "issue list"))
        self.world.issues[BETA] = [stalled_issue(BETA, 6)]
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(len(self.posts), 1)
        text = self.posts[0]["text"]
        self.assertIn("alpha 数据读取失败：issue 列表", text)
        self.assertIn("beta #6", text)
        rec = self.state().findings["stalled:%s#5" % ALPHA]
        self.assertEqual(rec.status, "active")
        self.assertTrue(rec.posted)
        self.assertTrue(os.path.exists(self.path("last-success")))

    def test_ci_failure_in_one_stage_does_not_resolve_its_findings(self):
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.world.on_session = creates_issue()
        self.run_daily()
        self.world.runs[ALPHA] = []
        self.world.fail.add((ALPHA, "run list"))
        self.run_daily()
        self.assertEqual(self.state().findings["ci:%s:CI" % ALPHA].status, "active")
        self.world.fail.clear()
        self.run_daily()
        self.assertEqual(self.state().findings["ci:%s:CI" % ALPHA].status, "resolved")

    def test_token_failure_exits_1_without_last_success(self):
        self.world.slack_token_ok = False
        self.world.issues[ALPHA] = [stalled_issue(ALPHA)]
        self.assertEqual(self.run_daily(), 1)
        self.assertFalse(os.path.exists(self.path("last-success")))
        self.assertEqual(self.posts, [])
        self.assertFalse(self.runs()[0]["ok"])
        self.assertEqual(self.runs()[0]["stage"], "token")

    def test_slack_failure_exits_1_without_last_success_and_retries_the_post(self):
        self.world.issues[ALPHA] = [stalled_issue(ALPHA)]
        self.post_fails = True
        self.assertEqual(self.run_daily(), 1)
        self.assertFalse(os.path.exists(self.path("last-success")))
        self.assertFalse(self.runs()[0]["ok"])
        self.assertFalse(self.state().findings["stalled:%s#5" % ALPHA].posted)
        self.assertEqual(len(os.listdir(self.path("work"))), 1)  # kept for inspection
        self.post_fails = False
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(len(self.posts), 1)
        self.assertIn("#5", self.posts[0]["text"])

    def test_dry_run_writes_nothing(self):
        self.world.issues[ALPHA] = [stalled_issue(ALPHA)]
        self.world.runs[BETA] = [ci_run(BETA)]
        self.world.on_session = creates_issue()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.run_daily(dry_run=True), 0)
        self.assertIn("#5", out.getvalue())
        self.assertFalse(os.path.exists(self.state_dir))
        self.assertEqual(self.posts, [])
        self.assertEqual(self.world.count("cc"), 0)
        self.assertEqual(self.world.count("aws"), 0)
        self.assertEqual(self.world.edits, [])
        self.assertFalse(any(c["argv"][:3] == ["gh", "issue", "create"] for c in self.world.calls))

    def test_dry_run_uses_a_copy_of_the_state(self):
        self.world.issues[ALPHA] = [stalled_issue(ALPHA)]
        self.run_daily()
        self.world.issues[ALPHA] = []
        with open(self.path("state.json"), encoding="utf-8") as fh:
            before = fh.read()
        with contextlib.redirect_stdout(io.StringIO()):
            self.run_daily(dry_run=True)
        with open(self.path("state.json"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), before)

    def test_second_run_waits_for_lock_then_exits_75(self):
        cfg = self.make_cfg(limits=Limits(lock_wait_seconds=0.2))
        with StateStore(self.state_dir).lock(5):
            self.assertEqual(self.run_daily(cfg=cfg), 75)
        self.assertEqual(self.posts, [])
        self.assertEqual(self.world.calls, [])
        self.assertFalse(os.path.exists(self.path("last-success")))

    def test_old_work_directories_are_pruned(self):
        work = self.path("work")
        for name in ("20261201T000000Z", "20261211T000000Z", "notes"):
            os.makedirs(os.path.join(work, name))
        self.run_daily()
        self.assertEqual(sorted(os.listdir(work)), ["20261211T000000Z", "notes"])

    def test_naive_clock_is_refused_by_the_message_layer(self):
        self.world.issues[ALPHA] = [stalled_issue(ALPHA)]
        naive = NOW.replace(tzinfo=None)
        self.assertEqual(self.run_daily(now=naive), 1)


class CollectionTests(DailyCase):
    def test_big_tick_log_is_read_from_its_tail(self):
        self.write_ticks(filler=200 * 1024)
        self.world.runs[ALPHA] = []
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(self.posts, [])

    def test_tick_complete_older_than_the_tail_counts_as_missing(self):
        with open(self.cfg.projects[0].tick_log, "w", encoding="utf-8") as fh:
            fh.write("[dispatcher-tick] 00:55:09 Tick complete. Dispatched: <none>\n")
            fh.write(("y" * 99 + "\n") * 1500)
        stamp = (NOW - datetime.timedelta(minutes=1)).timestamp()
        os.utime(self.cfg.projects[0].tick_log, (stamp, stamp))
        self.run_daily()
        self.assertIn("alpha 调度器：tick 日志里没有完成记录", self.posts[0]["text"])

    def test_missing_cron_line_and_tick_log_are_findings(self):
        self.world.crontab = "*/5 * * * * run # marker-beta\n"
        os.unlink(self.cfg.projects[0].tick_log)
        self.run_daily()
        text = self.posts[0]["text"]
        self.assertIn("alpha 调度器：crontab 里没有调度行", text)
        self.assertIn("alpha 调度器：找不到 tick 日志", text)

    def test_osv_stage_failure_is_reported_for_that_project_only(self):
        self.world.fail.add((ALPHA, "tarball"))
        self.run_daily()
        self.assertIn("alpha 数据读取失败：CVE 扫描", self.posts[0]["text"])
        self.assertNotIn("beta", self.posts[0]["text"])

    def test_medium_advisories_are_saved_for_the_weekly_report(self):
        with open(os.path.join(HERE, "fixtures", "osv.json"), encoding="utf-8") as fh:
            self.world.osv_reports["alpha"] = json.load(fh)
        self.world.on_session = creates_issue()
        self.run_daily()
        with open(self.path("osv/alpha.json"), encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual([a["package"] for a in saved], ["other-lib"])
        self.assertEqual(saved[0]["severity"], "medium")
        self.assertEqual(oct(os.stat(self.path("osv/alpha.json")).st_mode & 0o777), "0o600")


class ProposalTests(DailyCase):
    def test_create_runs_one_guarded_session_and_links_the_proposal(self):
        self.cfg = self.make_cfg(extra_write_dirs=[os.path.join(self.tmp, "extra")])
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.world.on_session = creates_issue()
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(len(self.world.sessions), 1)
        sess = self.world.sessions[0]
        self.assertEqual(sess["env"]["GH_TOKEN"], GH_TOKEN)
        self.assertEqual(sess["guard"], {
            "write_dirs": [sess["cwd"], os.path.join(self.tmp, "extra")],
            "write_repos": [ALPHA], "public_repos": [BETA, PIPELINE],
            "deny_patterns": PRIVATE_PATTERNS, "allowed_labels": ["proposal"],
            "dry_run": False})
        self.assertEqual(sess["input"]["repo"], ALPHA)
        self.assertEqual(sess["input"]["action"], "create")
        self.assertEqual(sess["input"]["key"], "ci:%s:CI" % ALPHA)
        self.assertEqual(sess["input"]["dependabot_prs"], [])
        self.assertEqual(sess["input"]["public"], False)
        self.assertEqual(sess["add_dirs"], [sess["input"]["code_dir"]])
        self.assertTrue(sess["input"]["code_dir"].endswith("/alpha/src/alpha-main"))
        self.assertFalse(proposal_flow.inside(sess["guard_path"], sess["cwd"]))
        mint = [c for c in self.world.calls if c["argv"][0] == "bash"]
        self.assertEqual(len(mint), 1)
        self.assertEqual(mint[0]["argv"][-4:-1], ["/keys/app.pem", "example-org", "alpha"])
        text = self.posts[0]["text"]
        self.assertIn("<https://github.com/%s/issues/77|#77>（评审通过）" % ALPHA, text)
        self.assertIn("回 OK 加 autonomous", text)
        state = self.state()
        self.assertEqual(state.findings["ci:%s:CI" % ALPHA].issue, "%s#77" % ALPHA)
        self.assertEqual(state.created_today(NOW, "UTC"), 1)
        self.assertEqual(state.threads["%s#77" % ALPHA], "1700000000.000001")
        self.assertEqual([e[1:] for e in self.world.edits],
                         [(ALPHA, 77, ["proposal-reviewed"], ["proposal"])])
        self.assertEqual(self.runs()[0]["created"], 1)

    def test_private_sessions_run_first_and_private_source_is_gone_before_public_ones(self):
        self.world.runs[ALPHA] = [ci_run(ALPHA)]  # alpha is private, beta is public
        self.world.runs[BETA] = [ci_run(BETA)]
        self.cfg = self.make_cfg()
        self.cfg = dataclasses.replace(self.cfg, projects=list(reversed(self.cfg.projects)))
        seen = []

        def hook(world, sess):
            work = os.path.dirname(sess["cwd"])
            seen.append((sess["input"]["repo"],
                         os.path.isdir(os.path.join(work, "alpha")),
                         os.path.isdir(os.path.join(work, "beta")),
                         os.path.exists(os.path.join(work, "session-0")),
                         os.path.exists(os.path.join(work, "guard-0.json"))))
            creates_issue()(world, sess)

        self.world.on_session = hook
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(seen, [(ALPHA, True, True, True, True),
                                (BETA, False, True, False, False)])

    def test_failed_private_cleanup_stops_public_sessions(self):
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.world.runs[BETA] = [ci_run(BETA)]
        self.world.on_session = creates_issue()
        def refuse(path, **kw):  # the final best-effort cleanup passes ignore_errors
            if not kw.get("ignore_errors"):
                raise OSError("busy")

        with mock.patch.object(daily.shutil, "rmtree", side_effect=refuse):
            self.assertEqual(self.run_daily(), 0)
        self.assertEqual([s["input"]["repo"] for s in self.world.sessions], [ALPHA])
        self.assertIn("提案会话没有运行：cleanup", self.posts[0]["text"])
        self.assertEqual(self.state().attempts, {})

    def test_private_path_that_survives_deletion_stops_public_sessions(self):
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.world.runs[BETA] = [ci_run(BETA)]
        self.world.on_session = creates_issue()
        with mock.patch.object(daily.shutil, "rmtree"):  # does nothing
            self.assertEqual(self.run_daily(), 0)
        self.assertEqual(len(self.world.sessions), 1)
        self.assertIn("提案会话没有运行：cleanup", self.posts[0]["text"])

    def test_reviewed_proposal_is_not_announced_again(self):
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.world.on_session = creates_issue()
        self.run_daily()
        self.run_daily()
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.world.sessions), 1)

    def test_new_proposal_already_in_the_pipeline_is_linked_without_a_review_state(self):
        self.world.runs[ALPHA] = [ci_run(ALPHA)]

        def created_then_taken(world, sess):
            creates_issue()(world, sess)
            world.status[(ALPHA, 77)] = status(("proposal", "autonomous"))

        self.world.on_session = created_then_taken
        self.assertEqual(self.run_daily(), 0)
        text = self.posts[0]["text"]
        link = "→ 提案 <https://github.com/%s/issues/77|#77>" % ALPHA
        self.assertIn(link + "\n", text)  # no （…） review state after the link
        self.assertEqual(self.world.edits, [])
        self.assertEqual(self.state().attempts, {})
        self.assertEqual(self.state().findings["ci:%s:CI" % ALPHA].issue, "%s#77" % ALPHA)

    def test_failed_review_is_pending_then_the_next_run_closes_the_issue(self):
        key = "ci:%s:CI" % ALPHA
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.world.on_session = creates_issue(
            marker="<!-- inspector-review: round=2 plan-eng-review=fail team=pass -->")
        self.run_daily()
        self.assertIn("（评审未完成，明天重试）", self.posts[0]["text"])
        self.assertNotIn("需要你决定", self.posts[0]["text"])
        self.assertEqual(self.world.edits, [])
        self.assertEqual(self.state().attempts, {key: 1})
        self.world.on_session = None
        self.run_daily()  # find_rereviews closes the proposal; no session runs
        self.assertEqual(self.world.count("cc"), 1)
        self.assertEqual(self.world.closes, [(ALPHA, 77)])
        self.assertEqual(self.world.issue_comments, [(ALPHA, 77, proposals.UNREVIEWED_COMMENT)])
        self.assertEqual(self.state().attempts, {key: 1})  # restarted: the close is one attempt
        self.assertIsNone(self.state().findings[key].issue)
        self.assertEqual(self.posts[1]["text"], "#77 复评：没有通过的评审记录，已关闭，之后重新提案")
        # the next local day the finding is proposed again, not stuck
        self.world.marked[ALPHA] = []  # the closed issue is no longer open
        self.run_daily(now=NOW + datetime.timedelta(days=1))
        self.assertEqual(self.world.count("cc"), 2)
        self.assertEqual([s["input"]["action"] for s in self.world.sessions], ["create", "create"])

    def test_missing_issue_after_the_session_retries_then_gets_stuck(self):
        key = "ci:%s:CI" % ALPHA
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.run_daily()
        self.assertIn("提案未建成，明天重试", self.posts[0]["text"])
        self.assertEqual(self.state().attempts, {key: 1})
        self.assertEqual(self.state().created_today(NOW, "UTC"), 1)  # the session took a slot
        self.run_daily()
        self.assertIn("提案两次没建成，需要你看日志", self.posts[1]["text"])
        self.assertEqual(self.state().attempts, {key: 2})
        sessions = self.world.count("cc")
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(self.world.count("cc"), sessions)  # stuck: no more sessions
        self.assertEqual(len(self.posts), 2)  # and no more messages
        self.assertEqual(self.runs()[-1]["stuck"], [key])

    def test_mint_failure_stops_every_session_and_counts_no_failure(self):
        self.world.mint_ok = False
        self.world.runs[ALPHA] = [ci_run(ALPHA, "CI")]
        self.world.runs[BETA] = [ci_run(BETA, "Build")]
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(self.world.count("bash"), 1)
        self.assertEqual(self.world.count("cc"), 0)
        self.assertEqual(self.state().attempts, {})
        text = self.posts[0]["text"]
        self.assertIn("提案会话没有运行：token_mint_failed", text)
        self.assertIn("alpha main 上「CI」失败", text)
        self.assertTrue(os.path.exists(self.path("last-success")))
        self.assertEqual(self.runs()[0]["session_error"], "token_mint_failed")
        self.assertIsNone(self.state().findings["ci:%s:CI" % ALPHA].issue)

    def test_guard_config_inside_a_write_directory_is_refused(self):
        cfg = self.make_cfg(extra_write_dirs=[self.state_dir])
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        with self.assertLogs("inspector.proposal_flow", "ERROR") as logs:
            self.assertEqual(self.run_daily(cfg=cfg), 0)
        self.assertIn("the guard config must be outside", "\n".join(logs.output))
        self.assertEqual(self.world.count("cc"), 0)
        self.assertIn("提案会话没有运行：config", self.posts[0]["text"])
        self.assertEqual(self.state().attempts, {})

    def test_repo_without_source_skips_its_action_without_a_failure(self):
        self.world.fail.add((ALPHA, "tarball"))
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.run_daily()
        self.assertEqual(self.world.count("bash"), 0)
        self.assertEqual(self.world.count("cc"), 0)
        self.assertEqual(self.state().attempts, {})
        self.assertIn("alpha 数据读取失败：CVE 扫描", self.posts[0]["text"])

    def test_unreadable_marked_issues_hold_the_repos_proposals(self):
        self.world.fail.add((ALPHA, "marked"))
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.run_daily()
        self.assertEqual(self.world.count("cc"), 0)
        self.assertEqual(self.state().attempts, {})
        self.assertIn("alpha 数据读取失败：提案", self.posts[0]["text"])

    def test_daily_cap_defers_the_rest_with_a_note(self):
        cfg = self.make_cfg(limits=Limits(lock_wait_seconds=1, new_proposals_per_day=1))
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.world.runs[BETA] = [ci_run(BETA)]
        self.world.on_session = creates_issue()
        self.run_daily(cfg=cfg)
        self.assertEqual(self.world.count("cc"), 1)
        self.assertIn("另有 1 个提案今天已达上限（1 个），明天继续", self.posts[0]["text"])

    def test_cap_counts_create_sessions(self):
        # the sessions leave no issue behind; each still took one of the slots
        self.world.runs[ALPHA] = [ci_run(ALPHA, "CI"), ci_run(ALPHA, "Build")]
        self.world.runs[BETA] = [ci_run(BETA, "CI"), ci_run(BETA, "Build")]
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(self.world.count("cc"), 3)
        self.assertEqual(self.state().created_today(NOW, "UTC"), 3)
        self.assertIn("另有 1 个提案今天已达上限（3 个），明天继续", self.posts[0]["text"])
        self.assertEqual(len(self.state().attempts), 3)

    def test_cve_action_carries_dependabot_prs_and_groups_the_project_line(self):
        with open(os.path.join(HERE, "fixtures", "osv.json"), encoding="utf-8") as fh:
            self.world.osv_reports["alpha"] = json.load(fh)
        self.world.dependabot[ALPHA] = [{"number": 9, "title": "Bump x",
                                         "url": "https://example.test/pr/9", "author": {}}]
        self.world.on_session = creates_issue()
        self.run_daily()
        sess = self.world.sessions[0]
        self.assertEqual(sess["input"]["key"], "cveissue:%s" % ALPHA)
        self.assertEqual(sess["input"]["dependabot_prs"],
                         [{"number": 9, "title": "Bump x", "url": "https://example.test/pr/9"}])
        self.assertIn("alpha 依赖有 1 个高危/严重漏洞 → 提案 <https://github.com/%s/issues/77|#77>"
                      % ALPHA, self.posts[0]["text"])
        self.assertEqual(self.state().findings["cveissue:" + ALPHA].issue, "%s#77" % ALPHA)

    def test_batch_proposal_claims_only_the_advisories_its_body_names(self):
        # P9: the session left CVE-2099-0011 out of the body; it stays unattached
        # and the next run's update adds it to the same issue.
        first, second = ("cve:%s:CVE-2099-0011" % ALPHA, "cve:%s:CVE-2099-0012" % ALPHA)
        self.world.osv_reports["alpha"] = two_advisories()
        self.world.on_session = creates_issue(ids=["GHSA-4444-5555-6666"])
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual([f["key"] for f in self.world.sessions[0]["input"]["findings"]],
                         [first, second])
        state = self.state()
        self.assertEqual(state.findings["cveissue:" + ALPHA].issue, "%s#77" % ALPHA)
        self.assertIsNone(state.findings[first].issue)
        self.assertEqual(state.findings[second].issue, "%s#77" % ALPHA)
        self.assertEqual(state.created_today(NOW, "UTC"), 1)
        # the new proposal is linked although the first advisory is not in it
        self.assertIn("• alpha 依赖有 2 个高危/严重漏洞 → 提案 <https://github.com/%s/issues/77|#77>"
                      "（评审通过）" % ALPHA, self.posts[0]["text"])

        def adds_the_rest(world, sess):
            world.bodies[(ALPHA, 77)] += "\nAlso GHSA-1111-2222-3333."

        self.world.on_session = adds_the_rest
        self.assertEqual(self.run_daily(), 0)
        sess = self.world.sessions[1]
        self.assertEqual((sess["input"]["action"], sess["input"]["issue"]), ("update", 77))
        self.assertEqual([f["key"] for f in sess["input"]["findings"]], [first])
        self.assertEqual(self.state().findings[first].issue, "%s#77" % ALPHA)
        self.assertEqual(self.state().created_today(NOW, "UTC"), 1)

    def test_advisory_summaries_reach_neither_the_session_nor_the_saved_advisories(self):
        # An advisory's summary is free text from strangers (F5); its IDs,
        # package, versions and severity still reach the session.
        with open(os.path.join(HERE, "fixtures", "osv.json"), encoding="utf-8") as fh:
            self.world.osv_reports["alpha"] = json.load(fh)
        self.world.on_session = creates_issue()
        self.run_daily()
        finding = self.world.sessions[0]["input"]["findings"][0]
        self.assertTrue(finding["detail"].startswith("example-lib 1.0.0 ("), finding["detail"])
        self.assertIn("Fixed in: 1.0.3, 1.1.0", finding["detail"])
        self.assertIn("CVE-2099-0001", finding["ids"])
        self.assertEqual(finding["severity"], "critical")
        session_input = json.dumps(self.world.sessions[0]["input"], ensure_ascii=False)
        with open(self.path("osv/alpha.json"), encoding="utf-8") as fh:
            saved = fh.read()
        self.assertNotIn('"summary"', saved)
        for summary in ("Prototype pollution in example-lib",
                        "A different advisory on the same package",
                        "Denial of service in other-lib"):
            self.assertNotIn(summary, session_input)
            self.assertNotIn(summary, saved)

    def _seed_cve_issue(self, labels):
        with open(os.path.join(HERE, "fixtures", "osv.json"), encoding="utf-8") as fh:
            self.world.osv_reports["alpha"] = json.load(fh)
        ts = NOW - datetime.timedelta(days=2)
        StateStore(self.state_dir).save(State({"cveissue:" + ALPHA: Record(
            kind="cveissue", project="alpha", repo=ALPHA, status="active", first_seen=ts,
            last_seen=ts, status_changed=ts, issue="%s#30" % ALPHA)}))
        self.world.status[(ALPHA, 30)] = labels

    @staticmethod
    def _edits_body(world, sess):
        """An update session that folds the advisories in: new body and review."""
        world.bodies[(ALPHA, 30)] = "Advisories: cve-2099-0001, GHSA-aaaa-bbbb-cccc"
        world.comments[(ALPHA, 30)] = [bot_comment(PASS2, "2026-12-12T00:59:00Z")]

    @staticmethod
    def _only_comments(world, sess):
        world.comments[(ALPHA, 30)] = [bot_comment(PASS2, "2026-12-12T00:59:00Z")]

    def test_update_starts_from_proposal_then_runs_one_session(self):
        self._seed_cve_issue(status(("proposal-reviewed",)))
        self.world.on_session = self._edits_body
        self.run_daily()
        self.assertEqual(self.world.sessions[0]["input"]["action"], "update")
        self.assertEqual(self.world.sessions[0]["input"]["issue"], 30)
        first, second = self.world.edits[0], self.world.edits[1]
        self.assertEqual(first[1:], (ALPHA, 30, ["proposal"], ["proposal-reviewed"]))
        self.assertEqual(second[1:], (ALPHA, 30, ["proposal-reviewed"], ["proposal"]))
        session_at = next(i for i, c in enumerate(self.world.calls) if c["argv"][0] == "cc")
        self.assertEqual(first[0], session_at)  # right before the session (len after append)
        self.assertLess(session_at, second[0])
        self.assertEqual(self.state().created_today(NOW, "UTC"), 0)  # updates are not creates
        self.assertEqual(self.state().findings["cve:%s:CVE-2099-0001" % ALPHA].issue,
                         "%s#30" % ALPHA)
        self.assertIn("→ 提案 <https://github.com/%s/issues/30|#30>（评审通过）" % ALPHA,
                      self.posts[0]["text"])

    def test_update_that_folds_the_advisories_counts_even_when_the_session_exits_nonzero(self):
        self._seed_cve_issue(status(("proposal-reviewed",)))
        self.world.on_session = self._edits_body
        self.world.session_rc = 1
        self.run_daily()
        self.assertEqual(self.state().findings["cve:%s:CVE-2099-0001" % ALPHA].issue,
                         "%s#30" % ALPHA)
        self.assertEqual(self.state().attempts, {})

    def test_update_that_only_comments_folds_nothing_and_is_retried(self):
        key = "cveissue:" + ALPHA
        self._seed_cve_issue(status(("proposal-reviewed",)))
        self.world.comments[(ALPHA, 30)] = [bot_comment(PASS2, "2026-12-12T00:10:00Z")]
        self.world.on_session = self._only_comments
        self.run_daily()
        self.assertIsNone(self.state().findings["cve:%s:CVE-2099-0001" % ALPHA].issue)
        self.assertEqual(self.state().attempts, {key: 1})
        text = self.posts[0]["text"]
        self.assertIn("alpha 依赖有 1 个高危/严重漏洞 → 提案未更新，明天重试", text)
        self.assertNotIn("评审通过", text)
        self.assertNotIn("<https://github.com", text)
        # begin_update's swap, then apply_review put the label back
        self.assertEqual([e[3:] for e in self.world.edits],
                         [(["proposal"], ["proposal-reviewed"]),
                          (["proposal-reviewed"], ["proposal"])])

    def test_update_that_never_folds_gets_stuck_then_stops(self):
        key = "cveissue:" + ALPHA
        self._seed_cve_issue(status(("proposal-reviewed",)))
        self.world.comments[(ALPHA, 30)] = [bot_comment(PASS2, "2026-12-12T00:10:00Z")]
        self.world.on_session = self._only_comments
        self.run_daily()
        self.run_daily()
        self.assertIn("提案两次没更新成，需要你看日志", self.posts[1]["text"])
        self.assertEqual(self.state().attempts, {key: 2})
        self.assertEqual(self.world.count("cc"), 2)
        self.run_daily()
        self.assertEqual(self.world.count("cc"), 2)
        self.assertEqual(self.runs()[-1]["stuck"], [key])

    def test_update_target_is_not_also_re_reviewed(self):
        self._seed_cve_issue(status(("proposal",), edited="2026-12-12T00:58:00Z"))
        self.world.marked[ALPHA] = [{"number": 30, "author": {"login": "app/example-app"},
                                     "body": "b\n<!-- inspector-key: cveissue:%s -->" % ALPHA}]
        self.world.comments[(ALPHA, 30)] = [bot_comment(PASS2, "2026-12-12T00:55:00Z")]
        self.world.on_session = self._edits_body
        self.run_daily()
        self.assertEqual([s["input"]["action"] for s in self.world.sessions], ["update"])

    def _update_goes_hands_off(self, during_session):
        """An update of #30 for an advisory posted earlier; `during_session` is
        #30's status from the update session on. The session folds nothing."""
        with open(os.path.join(HERE, "fixtures", "osv.json"), encoding="utf-8") as fh:
            self.world.osv_reports["alpha"] = json.load(fh)
        ts = NOW - datetime.timedelta(days=2)

        def rec(kind, issue=None):
            return Record(kind=kind, project="alpha", repo=ALPHA, status="active",
                          first_seen=ts, last_seen=ts, status_changed=ts, posted=True,
                          issue=issue)

        StateStore(self.state_dir).save(State({
            "cveissue:" + ALPHA: rec("cveissue", "%s#30" % ALPHA),
            "cve:%s:CVE-2099-0001" % ALPHA: rec("cve")}))
        self.world.status[(ALPHA, 30)] = status(("proposal-reviewed",))
        self.world.on_session = lambda world, sess: world.status.__setitem__(
            (ALPHA, 30), during_session)
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual([s["input"]["action"] for s in self.world.sessions], ["update"])
        # No 提案未更新，明天重试 (no later run retries this update), no other
        # line, no failed attempt, and no label change after the session.
        self.assertEqual(self.posts, [])
        self.assertEqual(self.state().attempts, {})
        self.assertEqual([e[1:] for e in self.world.edits],
                         [(ALPHA, 30, ["proposal"], ["proposal-reviewed"])])  # begin_update's
        self.assertIsNone(self.state().findings["cve:%s:CVE-2099-0001" % ALPHA].issue)
        self.assertTrue(self.runs()[-1]["ok"])

    def test_update_whose_issue_enters_the_pipeline_during_the_session_is_left_alone(self):
        # P21: as F1's hands-off for a review.
        self._update_goes_hands_off(status(("proposal", "autonomous")))

    def test_update_whose_issue_is_closed_during_the_session_is_left_alone(self):
        self._update_goes_hands_off(status(("proposal",), state="CLOSED", reason="NOT_PLANNED"))

    def test_mint_failure_before_an_update_changes_no_label(self):
        self._seed_cve_issue(status(("proposal-reviewed",)))
        self.world.mint_ok = False
        self.run_daily()
        self.assertEqual(self.world.edits, [])
        self.assertIn("提案会话没有运行：token_mint_failed", self.posts[0]["text"])

    def test_update_is_skipped_when_the_issue_changed_after_planning(self):
        self._seed_cve_issue([status(("proposal-reviewed",)),  # sync
                              status(("proposal-reviewed",)),  # plan
                              status(("autonomous", "proposal-reviewed"))])  # begin_update
        self.run_daily()
        self.assertEqual(self.world.count("cc"), 0)
        self.assertEqual(self.world.edits, [])
        self.assertEqual(self.state().attempts, {})

    def test_cve_held_while_the_proposal_is_in_the_pipeline(self):
        self._seed_cve_issue(status(("autonomous", "in-progress")))
        self.run_daily()
        self.assertEqual(self.world.count("cc"), 0)
        self.assertIn("alpha 又发现 1 个高危/严重漏洞，等 #30 关闭后再提", self.posts[0]["text"])


EDITED = "2026-12-11T21:00:00Z"  # after the passing review of 20:30


class RereviewTests(DailyCase):
    def _proposal(self, comments, edited=None):
        key = "ci:%s:CI" % ALPHA
        self.world.marked[ALPHA] = [{"number": 40, "author": {"login": "app/example-app"},
                                     "body": "b\n<!-- inspector-key: %s -->" % key}]
        self.world.status[(ALPHA, 40)] = status(created="2026-12-11T20:00:00Z", edited=edited)
        self.world.comments[(ALPHA, 40)] = comments
        ts = NOW - datetime.timedelta(days=1)
        return State({key: Record(
            kind="ci", project="alpha", repo=ALPHA, status="resolved", first_seen=ts,
            last_seen=ts, status_changed=ts, posted=True, issue="%s#40" % ALPHA)})

    def _unreviewed_proposal(self):
        """#40 passed its review at 20:30 and the owner edited the body at 21:00;
        its re-review session posts a new passing marker."""
        state = self._proposal([bot_comment(PASS2, "2026-12-11T20:30:00Z")], edited=EDITED)
        self.world.on_session = lambda w, s: w.comments.__setitem__(
            (ALPHA, 40), [bot_comment(PASS2)])
        return state

    def test_unreviewed_issue_closed_and_detached(self):
        key = "ci:%s:CI" % ALPHA
        state = self._proposal([])
        state.attempts[key] = 1  # an earlier attempt belonged to the closed issue's review
        state.threads["%s#40" % ALPHA] = "1699999999.000100"
        StateStore(self.state_dir).save(state)
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(self.world.count("cc"), 0)  # no session
        self.assertEqual(self.world.issue_comments, [(ALPHA, 40, proposals.UNREVIEWED_COMMENT)])
        self.assertEqual(self.world.closes, [(ALPHA, 40)])
        after = self.state()
        self.assertIsNone(after.findings[key].issue)
        self.assertEqual(after.attempts[key], 1)
        self.assertEqual([(p["text"], p.get("thread_ts")) for p in self.posts],
                         [("#40 复评：没有通过的评审记录，已关闭，之后重新提案",
                           "1699999999.000100")])

    def test_unreviewed_issue_that_cannot_be_closed_is_left_for_the_next_run(self):
        key = "ci:%s:CI" % ALPHA
        StateStore(self.state_dir).save(self._proposal([]))
        self.world.fail.add((ALPHA, "close"))
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(self.world.closes, [])
        after = self.state()
        self.assertEqual(after.findings[key].issue, "%s#40" % ALPHA)
        self.assertEqual(after.attempts, {})
        self.assertEqual(self.posts, [])
        self.world.fail.clear()
        self.run_daily()
        self.assertEqual(self.world.closes, [(ALPHA, 40)])
        self.assertIsNone(self.state().findings[key].issue)

    def test_unreviewed_issue_whose_comment_fails_is_not_closed(self):
        StateStore(self.state_dir).save(self._proposal([]))
        self.world.fail.add((ALPHA, "issue comment"))
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(self.world.closes, [])
        self.assertEqual(self.state().attempts, {})

    def test_rereview_result_goes_to_stored_thread(self):
        state = self._unreviewed_proposal()
        state.threads["%s#40" % ALPHA] = "1699999999.000100"
        StateStore(self.state_dir).save(state)
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(self.world.sessions[0]["input"]["action"], "rereview")
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0]["text"], "#40 复评：评审通过")
        self.assertEqual(self.posts[0]["thread_ts"], "1699999999.000100")
        self.assertEqual([e[1:] for e in self.world.edits],
                         [(ALPHA, 40, ["proposal-reviewed"], ["proposal"])])

    def test_rereview_without_a_stored_thread_joins_the_root_message(self):
        StateStore(self.state_dir).save(self._unreviewed_proposal())
        self.world.issues[ALPHA] = [stalled_issue(ALPHA)]
        self.run_daily()
        self.assertEqual(len(self.posts), 1)
        self.assertNotIn("thread_ts", self.posts[0])
        lines = self.posts[0]["text"].split("\n")
        self.assertIn("#5", lines[1])
        self.assertEqual(lines[-1], "#40 复评：评审通过")

    def _edited_pipeline_proposal(self):
        key = "suggestion:%s:one" % PIPELINE
        self.world.marked[PIPELINE] = [{"number": 41, "author": {"login": "app/example-app"},
                                        "body": "b\n<!-- inspector-key: %s -->" % key}]
        self.world.status[(PIPELINE, 41)] = status(created="2026-12-11T20:00:00Z",
                                                   edited="2026-12-12T00:58:00Z")
        self.world.comments[(PIPELINE, 41)] = [bot_comment(PASS2, "2026-12-12T00:50:00Z")]
        self.world.on_session = lambda w, s: w.comments.__setitem__(
            (PIPELINE, 41), [bot_comment(PASS2, "2026-12-12T00:59:30Z")])
        StateStore(self.state_dir).save(State(threads={"%s#41" % PIPELINE: "1699999999.000100"}))

    def test_pipeline_repo_proposal_is_re_reviewed_with_its_own_source(self):
        self._edited_pipeline_proposal()
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(len(self.world.sessions), 1)
        sess = self.world.sessions[0]
        self.assertEqual((sess["input"]["action"], sess["input"]["repo"]), ("rereview", PIPELINE))
        self.assertEqual(sess["input"]["issue"], 41)
        self.assertIn("/fetched/", sess["input"]["code_dir"])
        self.assertTrue(sess["input"]["code_dir"].endswith("/src/pipeline-main"))
        self.assertEqual(sess["add_dirs"], [sess["input"]["code_dir"]])
        self.assertEqual(sess["guard"]["write_repos"], [PIPELINE])
        self.assertEqual(self.posts[0]["text"], "#41 复评：评审通过")
        self.assertEqual(self.posts[0]["thread_ts"], "1699999999.000100")
        self.assertEqual(self.world.count("osv-scanner"), 2)  # the project repos only

    def test_pipeline_repo_that_is_also_a_project_is_looked_at_once(self):
        self._edited_pipeline_proposal()
        cfg = self.make_cfg()
        cfg = dataclasses.replace(cfg, projects=[dataclasses.replace(
            cfg.projects[1], id="pipeline", repo=PIPELINE, cron_marker="marker-beta")])
        self.assertEqual(self.run_daily(cfg=cfg), 0)
        self.assertEqual(len(self.world.sessions), 1)
        self.assertTrue(self.world.sessions[0]["input"]["code_dir"].endswith("/pipeline/src/pipeline-main"))

    def test_pipeline_repo_without_a_source_is_skipped_without_a_failure(self):
        self._edited_pipeline_proposal()
        self.world.fail.add((PIPELINE, "tarball"))
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(self.world.count("cc"), 0)
        self.assertEqual(self.state().attempts, {})
        self.assertIn("%s 数据读取失败：源码下载" % PIPELINE, self.posts[0]["text"])

    def test_unreadable_pipeline_repo_is_reported_as_a_failed_rereview(self):
        self.world.fail.add((PIPELINE, "marked"))
        self.assertEqual(self.run_daily(), 0)
        self.assertIn("%s 数据读取失败：复评" % PIPELINE, self.posts[0]["text"])
        self.assertTrue(os.path.exists(self.path("last-success")))

    def test_rereview_alone_makes_a_root_message(self):
        StateStore(self.state_dir).save(self._unreviewed_proposal())
        self.run_daily()
        self.assertEqual(self.posts[0]["text"], "#40 复评：评审通过")

    def _threaded_proposal(self):
        state = self._unreviewed_proposal()
        state.threads["%s#40" % ALPHA] = "1699999999.000100"
        StateStore(self.state_dir).save(state)

    def _passed_but_still_proposal(self, edited=None):
        """#40 passed its review at 20:30, but the swap to proposal-reviewed
        failed then: it still carries `proposal`. One failed attempt is on record."""
        state = self._unreviewed_proposal()
        state.threads["%s#40" % ALPHA] = "1699999999.000100"
        state.attempts["ci:%s:CI" % ALPHA] = 1
        StateStore(self.state_dir).save(state)
        self.world.status[(ALPHA, 40)] = status(created="2026-12-11T20:00:00Z", edited=edited)
        self.world.comments[(ALPHA, 40)] = [bot_comment(PASS2, "2026-12-11T20:30:00Z")]

    def test_passing_review_that_kept_its_proposal_label_is_promoted_without_a_session(self):
        # P10: the run swaps the labels itself and reports a review result.
        self._passed_but_still_proposal()
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(self.world.count("cc"), 0)  # no session
        self.assertEqual(self.world.count("bash"), 0)  # and no token minted
        self.assertEqual([e[1:] for e in self.world.edits],
                         [(ALPHA, 40, ["proposal-reviewed"], ["proposal"])])
        self.assertEqual([(p["text"], p.get("thread_ts")) for p in self.posts],
                         [("#40 复评：评审通过", "1699999999.000100")])
        self.assertEqual(self.state().attempts, {})
        self.assertEqual(self.runs()[-1]["sessions"], 0)
        self.run_daily()  # now labelled proposal-reviewed: nothing more to do
        self.assertEqual((len(self.world.edits), len(self.posts)), (1, 1))

    def test_passing_review_followed_by_an_edit_is_re_reviewed(self):
        self._passed_but_still_proposal(edited="2026-12-11T21:00:00Z")
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual([s["input"]["action"] for s in self.world.sessions], ["rereview"])
        session_at = next(i for i, c in enumerate(self.world.calls) if c["argv"][0] == "cc")
        self.assertEqual([e[1:] for e in self.world.edits],
                         [(ALPHA, 40, ["proposal-reviewed"], ["proposal"])])
        self.assertLess(session_at, self.world.edits[0][0])  # swapped after the new review
        self.assertEqual(self.posts[0]["text"], "#40 复评：评审通过")

    def test_proposal_in_the_pipeline_is_not_re_reviewed(self):
        self._threaded_proposal()
        self.world.status[(ALPHA, 40)] = status(("proposal", "in-progress"),
                                                created="2026-12-11T20:00:00Z")
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(self.world.count("cc"), 0)
        self.assertEqual(self.world.edits, [])
        self.assertEqual(self.posts, [])
        self.assertEqual(self.state().attempts, {})

    def test_proposal_that_enters_the_pipeline_during_its_review_is_left_alone(self):
        self._threaded_proposal()
        open_status = status(created="2026-12-11T20:00:00Z", edited=EDITED)
        self.world.status[(ALPHA, 40)] = [
            open_status, open_status,  # the status sync, then find_rereviews
            status(("proposal", "autonomous"), created="2026-12-11T20:00:00Z",
                   edited=EDITED)]  # apply_review
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(self.world.count("cc"), 1)  # its session posted a passing marker
        self.assertEqual(self.world.edits, [])  # but no label changes on it now
        self.assertEqual(self.posts, [])  # no 复评 line: nothing is retried
        self.assertEqual(self.state().attempts, {})  # and no failed attempt
        self.assertTrue(self.runs()[-1]["ok"])


class HelperTests(DailyCase):
    def _finding(self, kind, **kw):
        return Finding(key="idle:%s#7:in-progress" % ALPHA, kind=kind, project="alpha",
                       repo=ALPHA, title="t", detail="d", url="u", **kw)

    def test_idle_item_needs_hours(self):
        self.assertIsNone(daily.make_item(self._finding("idle"), None, None))
        item = daily.make_item(self._finding("idle", hours=8), None, None)
        self.assertEqual(item.kind, "idle")

    def test_a_link_needs_an_issue_number(self):
        f = dataclasses.replace(self._finding("ci"), key="ci:%s:CI" % ALPHA)
        self.assertIsNone(daily.make_item(f, None, None).issue_url)
        self.assertIsNone(daily.make_item(f, "%s#x" % ALPHA, None).issue_url)
        item = daily.make_item(f, "%s#12" % ALPHA, "reviewed")
        self.assertEqual((item.issue_no, item.state), (12, "reviewed"))
        self.assertEqual(item.issue_url, "https://github.com/%s/issues/12" % ALPHA)
        retry = daily.make_item(f, "%s#12" % ALPHA, "create-retry")
        self.assertIsNone(retry.issue_url)

    def test_logging_handlers_mask_registered_secrets(self):
        root = logging.getLogger("inspector")
        before = list(root.handlers)
        self.addCleanup(lambda: [root.removeHandler(h) or h.close()
                                 for h in list(root.handlers) if h not in before])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):  # the stream handler keeps this stream
            daily.configure_logging(self.cfg, dry_run=False)
        added = [h for h in root.handlers if h not in before]
        self.assertEqual(len(added), 2)
        for handler in added:
            self.assertTrue(any(isinstance(f, slack.Redactor) for f in handler.filters))
        slack.register_secret(SLACK_TOKEN)
        logging.getLogger("inspector.daily").warning("leak %s", SLACK_TOKEN)
        self.assertNotIn(SLACK_TOKEN, err.getvalue())
        with open(daily.log_path(self.cfg), encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("leak ***", content)
        self.assertNotIn(SLACK_TOKEN, content)

    def test_dry_run_logging_creates_no_files(self):
        root = logging.getLogger("inspector")
        before = list(root.handlers)
        self.addCleanup(lambda: [root.removeHandler(h) or h.close()
                                 for h in list(root.handlers) if h not in before])
        daily.configure_logging(self.cfg, dry_run=True)
        self.assertFalse(os.path.exists(self.state_dir))

    def test_cli_daily_runs_the_daily_flow(self):
        path = os.path.join(self.tmp, "cfg.json")
        with open(os.path.join(os.path.dirname(os.path.abspath(cli.__file__)),
                               "inspector.example.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        with mock.patch.object(daily, "configure_logging") as logs, \
                mock.patch.object(daily, "run_daily", return_value=0) as run:
            self.assertEqual(cli.main(["daily", "--config", path, "--dry-run"]), 0)
        logs.assert_called_once()
        self.assertTrue(run.call_args.args[3])
        self.assertIsInstance(run.call_args.args[1], Deps)
        self.assertIsNotNone(run.call_args.args[2].tzinfo)


if __name__ == "__main__":
    unittest.main()
