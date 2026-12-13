"""One fake machine for the job tests (daily, weekly): gh, aws, crontab, git,
osv-scanner, the token script, the metrics report and the model launcher."""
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

from inspector.config import (Config, Host, ModelCfg, PipelineRepo, ReviewCfg, SessionApp,
                              Slack, Watchdog)
from inspector.model import Limits, Project
from inspector.runner import Result, Runner
from inspector.state import StateStore

HERE = os.path.dirname(os.path.abspath(__file__))
UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 12, 1, 0, tzinfo=UTC)
ALPHA, BETA = "example-org/alpha", "example-org/beta"
PIPELINE = "example-org/pipeline"
# secret-word plus the private project alpha: owner/name, then its bounded name and id
PRIVATE_PATTERNS = ["secret-word", r"example\-org/alpha", r"(?<![A-Za-z0-9])alpha(?![A-Za-z0-9])"]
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
    """Every call is recorded in `calls`."""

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
        self.closes = []  # (repo, number)
        self.issue_comments = []  # (repo, number, body) of `gh issue comment`
        self._last_input = None
        # the weekly job's reads
        self.merged = {}  # repo -> PR dicts for `pr list --state merged`
        self.week_runs = {}  # repo -> run dicts for `run list --created`
        self.week_issues = {}  # repo -> issue dicts for `issue list --state all`
        self.labels = {}  # (repo, n) -> [(label, createdAt)]
        self.metrics_report = None  # stdout of metrics-report.sh; None: it fails
        self.worktrees = {}  # local dir -> `worktree list --porcelain` text; None: fails

    def _repo(self, argv):
        if "-R" in argv:
            return argv[argv.index("-R") + 1]
        for part in argv:
            m = re.match(r"repos/([^/]+/[^/]+)/", part)
            if m:
                return m.group(1)
        return None

    def _timeline(self, argv):
        owner = next(a[6:] for a in argv if a.startswith("owner="))
        name = next(a[5:] for a in argv if a.startswith("name="))
        repo = "%s/%s" % (owner, name)
        if (repo, "labels") in self.fail:
            return Result(1, "", "HTTP 502: bad gateway\n")
        query = next(a for a in argv if a.startswith("query="))
        out = {}
        for number in re.findall(r"i(\d+): issue\(number: \d+\)", query):
            events = self.labels.get((repo, int(number)))
            out["i" + number] = None if events is None else {"timelineItems": {"nodes": [
                {"createdAt": at, "label": {"name": label}} for label, at in events]}}
        return ok({"data": {"repository": out}})

    def _gh(self, argv, stdout_path):
        repo = self._repo(argv)
        sub = tuple(argv[1:3])

        def guarded(kind, value):
            if (repo, kind) in self.fail:
                return Result(1, "", "HTTP 502: bad gateway\n")
            return ok(value)

        def option(name):
            return argv[argv.index(name) + 1] if name in argv else None

        if sub == ("run", "list"):
            if "--created" in argv:
                return guarded("runs since", self.week_runs.get(repo, []))
            return guarded("run list", self.runs.get(repo, []))
        if sub == ("issue", "list"):
            if "number,author,body" in argv:
                return guarded("marked", self.marked.get(repo, []))
            if option("--state") == "all":
                return guarded("issues since", self.week_issues.get(repo, []))
            return guarded("issue list", self.issues.get(repo, []))
        if sub == ("pr", "list"):
            if "--author" in argv:
                return guarded("dependabot", self.dependabot.get(repo, []))
            if option("--state") == "merged":
                return guarded("merged", self.merged.get(repo, []))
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
        if sub == ("issue", "comment"):
            if (repo, "issue comment") in self.fail:
                return Result(1, "", "HTTP 502\n")
            self.issue_comments.append((repo, int(argv[3]), self._last_input))
            return ok("")
        if sub == ("issue", "close"):
            if (repo, "close") in self.fail:
                return Result(1, "", "HTTP 502\n")
            number = int(argv[3])
            self.closes.append((repo, number))
            entry = self.status.get((repo, number))
            if isinstance(entry, dict):
                issue = entry["data"]["repository"]["issue"]
                issue["state"], issue["stateReason"] = "CLOSED", "NOT_PLANNED"
            return ok("")
        if argv[1] == "api" and "graphql" in argv:
            if any(a.startswith("query=") and "timelineItems" in a for a in argv):
                return self._timeline(argv)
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
        data = None
        if os.path.exists(os.path.join(cwd, "input.json")):
            with open(os.path.join(cwd, "input.json"), encoding="utf-8") as fh:
                data = json.load(fh)
        sess = {"argv": argv, "env": env, "cwd": cwd, "guard": guard, "input": data,
                "guard_path": guard_path,
                "tools": argv[argv.index("--tools") + 1],
                "add_dirs": [argv[i + 1] for i, a in enumerate(argv) if a == "--add-dir"]}
        self.sessions.append(sess)
        if self.on_session:
            self.on_session(self, sess)

    def run(self, argv, *, input=None, timeout=None, env=None, cwd=None, stdout_path=None):
        self.calls.append({"argv": list(argv), "env": env, "cwd": cwd, "input": input,
                           "timeout": timeout})
        self._last_input = input
        head = argv[0]
        if head == "aws":
            return ok(SLACK_TOKEN + "\n") if self.slack_token_ok else Result(255, "", "denied")
        if head == "crontab":
            return ok(self.crontab)
        if head == "gh":
            return self._gh(list(argv), stdout_path)
        if head == "git":
            text = self.worktrees.get(argv[2])
            return Result(1, "", "fatal: not a git repository\n") if text is None else ok(text)
        if head == "osv-scanner":
            name = argv[-1].rsplit("/", 1)[-1].rsplit("-main", 1)[0]
            return Result(1, json.dumps(self.osv_reports.get(name, {"results": []})), "")
        if head == "bash" and argv[1].endswith("metrics-report.sh"):
            if self.metrics_report is None:
                return Result(1, "", "metrics-report: could not read\n")
            return ok(self.metrics_report)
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


def creates_issue(number=77, marker=PASS2, ids=None):
    """A session that files issue `number` with a review marker. Its body
    names the advisory IDs of every finding in the input, or only `ids`."""
    def hook(world, sess):
        repo, key = sess["input"]["repo"], sess["input"]["key"]
        named = ids if ids is not None else [
            i for f in sess["input"]["findings"] for i in f["ids"]]
        body = "body %s\n<!-- inspector-key: %s -->" % (" ".join(named), key)
        world.marked.setdefault(repo, []).append({
            "number": number, "author": {"login": "app/example-app"}, "body": body})
        world.bodies[(repo, number)] = body
        world.status[(repo, number)] = status()
        world.comments[(repo, number)] = [bot_comment(marker)]
    return hook


class JobCase(unittest.TestCase):
    """A temp state directory, a fake machine and a Slack double."""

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
            host=Host(), watchdog=Watchdog(), review=ReviewCfg(llm_team="/s/llm_team.sh", team_config="/s/team.yaml"))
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

    def path(self, name):
        return os.path.join(self.state_dir, name)

    def state(self):
        return StateStore(self.state_dir).load()

    def runs(self):
        with open(self.path("runs.jsonl"), encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]

    def texts(self):
        return [p["text"] for p in self.posts]
