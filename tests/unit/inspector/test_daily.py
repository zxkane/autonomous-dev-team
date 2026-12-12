import contextlib
import dataclasses
import datetime
import io
import json
import logging
import os
import re
import shlex
import tarfile
import tempfile
import unittest
from unittest import mock

from inspector import cli, daily, proposal_flow, slack
from inspector.config import (Config, Host, ModelCfg, PipelineRepo, SessionApp,
                              Slack, Watchdog)
from inspector.model import Finding, Limits, Project
from inspector.runner import Deps, Result, Runner
from inspector.state import Record, State, StateStore

HERE = os.path.dirname(os.path.abspath(__file__))
UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 12, 1, 0, tzinfo=UTC)
ALPHA, BETA = "example-org/alpha", "example-org/beta"
PIPELINE = "example-org/pipeline"
BOT = "example-app[bot]"
SLACK_TOKEN = "xoxb" + "-daily-test-token"
GH_TOKEN = "ghs_" + "Z9y8X7w6" * 5
ISO = "%Y-%m-%dT%H:%M:%SZ"


def ok(obj):
    return Result(0, obj if isinstance(obj, str) else json.dumps(obj), "")


def status(labels=("proposal",), state="OPEN", reason=None, created="2026-12-12T00:50:00Z",
           edited=None):
    return {"data": {"repository": {"issue": {
        "state": state, "stateReason": reason, "createdAt": created, "lastEditedAt": edited,
        "labels": {"nodes": [{"name": n} for n in labels]}}}}}


def ci_run(repo, workflow="CI"):
    return {"databaseId": 1, "workflowName": workflow, "status": "completed",
            "conclusion": "failure", "createdAt": "2026-12-11T10:00:00Z",
            "url": "https://github.com/%s/actions/runs/1" % repo, "event": "push"}


def stalled_issue(repo, number=5):
    return {"number": number, "title": "Stalled work", "labels": [{"name": "stalled"}],
            "updatedAt": "2026-12-12T00:30:00Z", "author": {"login": "example-owner"},
            "url": "https://github.com/%s/issues/%d" % (repo, number)}


def owner_comment(text):
    return {"user": {"login": "example-owner"}, "body": text,
            "created_at": "2026-12-12T00:31:00Z"}


def bot_comment(marker, created="2026-12-12T00:55:00Z"):
    return {"user": {"login": BOT}, "body": "review\n" + marker, "created_at": created}


PASS2 = "<!-- inspector-review: round=2 plan-eng-review=pass codex=pass -->"


def make_tar(path, top="repo-main"):
    with tarfile.open(path, "w:gz") as tf:
        data = b"hello\n"
        info = tarfile.TarInfo(top + "/README.md")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))


class World(Runner):
    """One fake machine: gh, aws, crontab, osv-scanner, the token script and
    the model launcher. Every call is recorded in `calls`."""

    def __init__(self, tmp):
        self.tmp = tmp
        self.calls = []
        self.sessions = []
        self.slack_token_ok = True
        self.mint_ok = True
        self.crontab = ""
        self.runs, self.issues, self.prs, self.dependabot = {}, {}, {}, {}
        self.comments, self.marked, self.status = {}, {}, {}
        self.bodies = {}  # (repo, n) -> issue body
        self.session_rc = 0
        self.fail = set()  # (repo, kind)
        self.osv_reports = {}  # project name -> osv-scanner JSON
        self.on_session = None
        self.edits = []

    def _repo(self, argv):
        if "-R" in argv:
            return argv[argv.index("-R") + 1]
        for part in argv:
            m = re.match(r"repos/([^/]+/[^/]+)/", part)
            if m:
                return m.group(1)
        return None

    def _gh(self, argv, stdout_path):
        repo = self._repo(argv)
        sub = tuple(argv[1:3])

        def guarded(kind, value):
            if (repo, kind) in self.fail:
                return Result(1, "", "HTTP 502: bad gateway\n")
            return ok(value)

        if sub == ("run", "list"):
            return guarded("run list", self.runs.get(repo, []))
        if sub == ("issue", "list"):
            if "number,author,body" in argv:
                return guarded("marked", self.marked.get(repo, []))
            return guarded("issue list", self.issues.get(repo, []))
        if sub == ("pr", "list"):
            if "--author" in argv:
                return guarded("dependabot", self.dependabot.get(repo, []))
            return guarded("pr list", self.prs.get(repo, []))
        if sub == ("issue", "view"):
            return guarded("issue_body", {"body": self.bodies.get((repo, int(argv[3])), "")})
        if sub == ("issue", "edit"):
            number = int(argv[3])
            add = [argv[i + 1] for i, a in enumerate(argv) if a == "--add-label"]
            remove = [argv[i + 1] for i, a in enumerate(argv) if a == "--remove-label"]
            self.edits.append((len(self.calls), repo, number, add, remove))
            entry = self.status.get((repo, number))
            if isinstance(entry, dict):
                nodes = entry["data"]["repository"]["issue"]["labels"]["nodes"]
                names = [n["name"] for n in nodes if n["name"] not in remove] + add
                nodes[:] = [{"name": n} for n in names]
            return ok("")
        if argv[1] == "api" and "graphql" in argv:
            owner = next(a[6:] for a in argv if a.startswith("owner="))
            name = next(a[5:] for a in argv if a.startswith("name="))
            number = int(next(a[7:] for a in argv if a.startswith("number=")))
            key = ("%s/%s" % (owner, name), number)
            entry = self.status.get(key)
            if entry is None:
                return Result(1, "", "not found\n")
            if isinstance(entry, list):
                value = entry.pop(0) if len(entry) > 1 else entry[0]
            else:
                value = entry
            return ok(value)
        if argv[1] == "api" and "--slurp" in argv:
            number = int(re.search(r"/issues/(\d+)/comments", argv[-1]).group(1))
            return guarded("comments", [self.comments.get((repo, number), [])])
        if argv[1] == "api" and argv[2].endswith("/tarball/main"):
            if (repo, "tarball") in self.fail:
                return Result(1, "", "HTTP 502\n")
            make_tar(stdout_path, top="%s-main" % repo.split("/")[1])
            return Result(0, "", "")
        return Result(127, "", "unexpected gh call %r" % (argv,))

    def _session(self, argv, env, cwd):
        settings = json.loads(argv[argv.index("--settings") + 1])
        command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        guard_path = shlex.split(command)[-1]
        with open(guard_path, encoding="utf-8") as fh:
            guard = json.load(fh)
        with open(os.path.join(cwd, "input.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        sess = {"argv": argv, "env": env, "cwd": cwd, "guard": guard, "input": data,
                "guard_path": guard_path,
                "add_dirs": [argv[i + 1] for i, a in enumerate(argv) if a == "--add-dir"]}
        self.sessions.append(sess)
        if self.on_session:
            self.on_session(self, sess)

    def run(self, argv, *, input=None, timeout=None, env=None, cwd=None, stdout_path=None):
        self.calls.append({"argv": list(argv), "env": env, "cwd": cwd, "input": input})
        head = argv[0]
        if head == "aws":
            return ok(SLACK_TOKEN + "\n") if self.slack_token_ok else Result(255, "", "denied")
        if head == "crontab":
            return ok(self.crontab)
        if head == "gh":
            return self._gh(list(argv), stdout_path)
        if head == "osv-scanner":
            name = argv[-1].rsplit("/", 1)[-1].rsplit("-main", 1)[0]
            return Result(1, json.dumps(self.osv_reports.get(name, {"results": []})), "")
        if head == "bash":
            return ok(GH_TOKEN + "\n") if self.mint_ok else Result(1, "", "no key")
        if head == "cc":
            self._session(list(argv), env, cwd)
            with open(stdout_path, "w", encoding="utf-8") as fh:
                fh.write("done\n")
            return Result(self.session_rc, "", "")
        return Result(127, "", "unexpected command %r" % (argv,))

    def count(self, head):
        return sum(1 for c in self.calls if c["argv"][0] == head)


def creates_issue(number=77, marker=PASS2):
    def hook(world, sess):
        repo, key = sess["input"]["repo"], sess["input"]["key"]
        world.marked.setdefault(repo, []).append({
            "number": number, "author": {"login": "app/example-app"},
            "body": "body\n<!-- inspector-key: %s -->" % key})
        world.status[(repo, number)] = status()
        world.comments[(repo, number)] = [bot_comment(marker)]
    return hook


class DailyCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = os.path.realpath(self._tmp.name)
        self.state_dir = os.path.join(self.tmp, "state")
        home = os.path.join(self.tmp, "home")
        os.mkdir(home)
        patcher = mock.patch.dict(os.environ, {"HOME": home, "PATH": "/usr/bin:/bin"}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        sink = logging.NullHandler()
        logging.getLogger("inspector").addHandler(sink)
        self.addCleanup(logging.getLogger("inspector").removeHandler, sink)
        self.world = World(self.tmp)
        self.world.crontab = "*/5 * * * * run # marker-alpha\n*/5 * * * * run # marker-beta\n"
        self.posts = []
        self.post_fails = False
        self.cfg = self.make_cfg()
        self.write_ticks()

    # -- builders ----------------------------------------------------------

    def make_cfg(self, **over):
        projects = [
            Project(id="alpha", repo=ALPHA, public=False, local_dir=self.tmp,
                    tick_log=os.path.join(self.tmp, "alpha-tick.log"),
                    cron_marker="marker-alpha"),
            Project(id="beta", repo=BETA, public=True, local_dir=self.tmp,
                    tick_log=os.path.join(self.tmp, "beta-tick.log"),
                    cron_marker="marker-beta")]
        base = dict(
            timezone="UTC", state_dir=self.state_dir, osv_binary="osv-scanner",
            slack=Slack(channel="CEXAMPLE0001", token_ssm_parameter="/p/token",
                        token_ssm_region="us-east-1"),
            model=ModelCfg(launcher=["cc"], model="opus[1m]", cc_project="proj-x"),
            session_app=SessionApp(app_id="123", pem_path="/keys/app.pem", login=BOT,
                                   token_script="/s/gh-app-token.sh"),
            trusted_authors=["example-owner"], deny_patterns=["secret-word"],
            extra_write_dirs=[], limits=Limits(lock_wait_seconds=1),
            pipeline_repo=PipelineRepo(repo=PIPELINE, public=True), projects=projects,
            host=Host(), watchdog=Watchdog())
        base.update(over)
        return Config(**base)

    def write_ticks(self, filler=0):
        stamp = (NOW - datetime.timedelta(minutes=5)).timestamp()
        for project in self.cfg.projects:
            with open(project.tick_log, "w", encoding="utf-8") as fh:
                fh.write("x" * filler + "\n" if filler else "")
                fh.write("[dispatcher-tick] 00:50:01 Starting tick\n"
                         "[dispatcher-tick] 00:55:09 Tick complete. Dispatched: <none>\n")
            os.utime(project.tick_log, (stamp, stamp))

    def http_post(self, url, headers, data, timeout):
        if self.post_fails:
            raise OSError("down")
        body = json.loads(data.decode("utf-8"))
        self.posts.append(body)
        return json.dumps({"ok": True, "ts": "1700000000.%06d" % len(self.posts)}).encode()

    def run_daily(self, now=NOW, dry_run=False, cfg=None):
        deps = Deps(self.world, self.http_post, lambda: now)
        return daily.run_daily(cfg or self.cfg, deps, now, dry_run)

    def path(self, name):
        return os.path.join(self.state_dir, name)

    def state(self):
        return StateStore(self.state_dir).load()

    def runs(self):
        with open(self.path("runs.jsonl"), encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]

    def texts(self):
        return [p["text"] for p in self.posts]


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
            "deny_patterns": ["secret-word"], "allowed_labels": ["proposal"],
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

    def test_review_that_failed_twice_marks_the_proposal_needs_decision(self):
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.world.on_session = creates_issue(
            marker="<!-- inspector-review: round=2 plan-eng-review=fail codex=pass -->")
        self.run_daily()
        self.assertIn("（评审未通过，需要你决定）", self.posts[0]["text"])
        self.assertEqual(self.world.edits, [])

    def test_unfinished_review_counts_a_failure_then_review_stuck(self):
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.world.on_session = creates_issue(
            marker="<!-- inspector-review: round=1 plan-eng-review=fail codex=pass -->")
        self.run_daily()
        self.assertIn("（评审未完成，明天重试）", self.posts[0]["text"])
        self.assertEqual(self.state().attempts, {"ci:%s:CI" % ALPHA: 1})
        self.world.on_session = None
        self.run_daily()  # find_rereviews picks the proposal up; the session adds nothing
        self.assertEqual(self.world.count("cc"), 2)
        self.assertEqual(self.state().attempts, {"ci:%s:CI" % ALPHA: 2})
        self.assertEqual(self.posts[1]["text"], "#77 复评：两次没评审完，需要你看日志")

    def test_missing_issue_after_the_session_retries_then_gets_stuck(self):
        key = "ci:%s:CI" % ALPHA
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.run_daily()
        self.assertIn("提案未建成，明天重试", self.posts[0]["text"])
        self.assertEqual(self.state().attempts, {key: 1})
        self.assertEqual(self.state().created_today(NOW, "UTC"), 0)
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


class RereviewTests(DailyCase):
    def _unreviewed_proposal(self):
        key = "ci:%s:CI" % ALPHA
        self.world.marked[ALPHA] = [{"number": 40, "author": {"login": "app/example-app"},
                                     "body": "b\n<!-- inspector-key: %s -->" % key}]
        self.world.status[(ALPHA, 40)] = status(created="2026-12-11T20:00:00Z")
        self.world.comments[(ALPHA, 40)] = []
        self.world.on_session = lambda w, s: w.comments.__setitem__(
            (ALPHA, 40), [bot_comment(PASS2)])
        ts = NOW - datetime.timedelta(days=1)
        return State({key: Record(
            kind="ci", project="alpha", repo=ALPHA, status="resolved", first_seen=ts,
            last_seen=ts, status_changed=ts, posted=True, issue="%s#40" % ALPHA)})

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

    def test_rereview_alone_makes_a_root_message(self):
        StateStore(self.state_dir).save(self._unreviewed_proposal())
        self.run_daily()
        self.assertEqual(self.posts[0]["text"], "#40 复评：评审通过")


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
