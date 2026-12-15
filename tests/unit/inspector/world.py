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

from inspector import review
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
HOST = "example-owner"  # the login of the host's own gh
SLACK_TOKEN = "xoxb" + "-daily-test-token"
GH_TOKEN = "ghs_" + "Z9y8X7w6" * 5
ISO = "%Y-%m-%dT%H:%M:%SZ"
FIRST_ISSUE = 77  # the number `gh issue create` gives the first issue it makes
DRAFT_TITLE = "Fix the failing check"  # drafts_issue's title for a new issue


def minted_token(i):
    """The i-th token the World mints, counted from 0: GH_TOKEN, then tokens of
    the same shape that differ from it and from each other."""
    return GH_TOKEN if i == 0 else "ghs_%04d" % i + "Z9y8X7w6" * 4 + "Z9y8"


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


PASS2 = "<!-- inspector-review: round=2 plan-eng-review=pass team=pass -->"


def make_tar(path, top="repo-main"):
    with tarfile.open(path, "w:gz") as tf:
        data = b"hello\n"
        info = tarfile.TarInfo(top + "/README.md")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))


class World(Runner):
    """Every call is recorded in `calls`. A gh call whose GH_TOKEN is one the
    World minted acts as the App (BOT); any other acts as the host's own gh
    (HOST). Times the World stamps (comments, edits, new issues) are NOW plus
    one second per recorded call, so a later call gets a later time."""

    def __init__(self, tmp):
        self.tmp = tmp
        self.calls = []
        self.sessions = []
        self.slack_token_ok = True
        self.mint_ok = True
        self.mints_left = None  # None: every mint works; n: only the next n do
        self.tokens = []  # every token minted, in order
        self.crontab = ""
        self.runs, self.issues, self.prs, self.dependabot = {}, {}, {}, {}
        self.failed_logs = {}  # repo -> `gh run view --log-failed` text; none: the read fails
        self.comments, self.marked, self.status = {}, {}, {}
        self.bodies = {}  # (repo, n) -> issue body
        self.session_rc = 0
        self.fail = set()  # (repo, kind)
        self.osv_reports = {}  # project name -> osv-scanner JSON
        self.on_session = None
        self.edits = []  # (call index, repo, number, add, remove) of label edits
        self.closes = []  # (repo, number)
        self.issue_comments = []  # (repo, number, body) of `gh issue comment`
        self.titles = {}  # (repo, n) -> issue title; unset: "Proposal <n>"
        self.next_issue = FIRST_ISSUE
        self.fail_create = False  # True: `issue create` fails; "lost": it makes the issue, then fails
        self.fail_comment = False  # the App's comments fail; the host's still go through
        self.created = []  # (repo, number, title, body, labels, token) per issue `issue create` made
        self.body_edits = []  # (call index, repo, number, title, body, token) per text edit
        self.on_create = None  # on_create(world, repo, number), right after `issue create` made it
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

    # -- the fake GitHub's issues -----------------------------------------

    def clock(self):
        """NOW plus one second per recorded call, as an ISO time."""
        return (NOW + datetime.timedelta(seconds=len(self.calls))).strftime(ISO)

    def is_open(self, repo, number):
        """False only for an issue whose (single) status says it is closed."""
        entry = self.status.get((repo, number))
        if isinstance(entry, dict):
            return entry["data"]["repository"]["issue"]["state"] == "OPEN"
        return True

    def body_of(self, repo, number):
        """The issue's body: from `bodies`, else from its marked listing, else ""."""
        if (repo, number) in self.bodies:
            return self.bodies[(repo, number)]
        for issue in self.marked.get(repo, []):
            if issue["number"] == number:
                return issue["body"]
        return ""

    def add_issue(self, repo, title, body, labels=("proposal",), *, app=True):
        """Open the next issue: listed with its author and body, its title and
        an open status. Returns its number."""
        number = self.next_issue
        self.next_issue += 1
        self.marked.setdefault(repo, []).append({
            "number": number, "author": {"login": "app/example-app" if app else HOST},
            "body": body})
        self.titles[(repo, number)] = title
        self.bodies[(repo, number)] = body
        self.status[(repo, number)] = status(tuple(labels), created=self.clock())
        self.comments.setdefault((repo, number), [])
        return number

    def set_text(self, repo, number, title, body):
        """Change an issue's text as an edit does: its listing follows and its
        lastEditedAt is now. A title of None keeps the title."""
        if title is not None:
            self.titles[(repo, number)] = title
        self.bodies[(repo, number)] = body
        for issue in self.marked.get(repo, []):
            if issue["number"] == number:
                issue["body"] = body
        entry = self.status.get((repo, number))
        for value in entry if isinstance(entry, list) else [entry]:
            if isinstance(value, dict):
                value["data"]["repository"]["issue"]["lastEditedAt"] = self.clock()

    def owner_edits(self, repo, number, body):
        """The owner rewrites the body of an issue on GitHub."""
        self.set_text(repo, number, None, body)

    def github_writes(self):
        """Every `gh issue create`, `gh issue comment` and `gh issue edit` call, in order."""
        return [c for c in self.calls if c["argv"][:2] == ["gh", "issue"]
                and c["argv"][2] in ("create", "comment", "edit")]

    def write_log(self):
        """github_writes() in short: "create", "comment", "edit" (title and
        body) or "label +added -removed"."""
        out = []
        for c in self.github_writes():
            argv = c["argv"]
            if argv[2] == "edit" and "--body-file" not in argv:
                labels = ["+" + argv[i + 1] for i, a in enumerate(argv) if a == "--add-label"]
                labels += ["-" + argv[i + 1] for i, a in enumerate(argv) if a == "--remove-label"]
                out.append("label " + " ".join(labels))
            else:
                out.append(argv[2])
        return out

    def _gh(self, argv, stdout_path, env=None, input=None):
        repo = self._repo(argv)
        sub = tuple(argv[1:3])
        token = (env or {}).get("GH_TOKEN")
        app = token is not None and token in self.tokens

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
        if sub == ("run", "view") and "--log-failed" in argv:
            if repo not in self.failed_logs:
                return Result(1, "", "failed to get run log: HTTP 410: Gone\n")
            return guarded("run view", self.failed_logs[repo])
        if sub == ("issue", "list"):
            if "number,author,body" in argv:  # --state open: a closed issue is not listed
                return guarded("marked", [i for i in self.marked.get(repo, [])
                                          if self.is_open(repo, i["number"])])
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
            number = int(argv[3])
            if option("--json") == "title,body":
                return guarded("issue view", {
                    "title": self.titles.get((repo, number), "Proposal %d" % number),
                    "body": self.body_of(repo, number)})
            return guarded("issue view", {"body": self.body_of(repo, number)})
        if sub == ("issue", "create"):
            if self.fail_create is True:
                return Result(1, "", "HTTP 502\n")
            title = option("--title")
            labels = [argv[i + 1] for i, a in enumerate(argv) if a == "--label"]
            number = self.add_issue(repo, title, input, labels, app=app)
            self.created.append((repo, number, title, input, labels, token))
            if self.on_create:
                self.on_create(self, repo, number)
            if self.fail_create == "lost":  # made on GitHub, but the reply never came
                return Result(1, "", "HTTP 502\n")
            return ok("https://github.com/%s/issues/%d\n" % (repo, number))
        if sub == ("issue", "edit") and "--body-file" in argv:
            number = int(argv[3])
            if (repo, "edit") in self.fail:
                return Result(1, "", "HTTP 502\n")
            self.body_edits.append((len(self.calls), repo, number, option("--title"), input, token))
            self.set_text(repo, number, option("--title"), input)
            return ok("")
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
            if (repo, "issue comment") in self.fail or (app and self.fail_comment):
                return Result(1, "", "HTTP 502\n")
            number = int(argv[3])
            self.issue_comments.append((repo, number, input))
            self.comments.setdefault((repo, number), []).append({
                "user": {"login": BOT if app else HOST}, "body": input,
                "created_at": self.clock()})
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
        head = argv[0]
        if head == "aws":
            return ok(SLACK_TOKEN + "\n") if self.slack_token_ok else Result(255, "", "denied")
        if head == "crontab":
            return ok(self.crontab)
        if head == "gh":
            return self._gh(list(argv), stdout_path, env, input)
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
        if head == "bash":  # the token script
            if not self.mint_ok or self.mints_left == 0:
                return Result(1, "", "no key")
            if self.mints_left is not None:
                self.mints_left -= 1
            token = minted_token(len(self.tokens))
            self.tokens.append(token)
            return ok(token + "\n")
        if head == "cc":
            self._session(list(argv), env, cwd)
            with open(stdout_path, "w", encoding="utf-8") as fh:
                fh.write("done\n")
            return Result(self.session_rc, "", "")
        return Result(127, "", "unexpected command %r" % (argv,))

    def count(self, head):
        return sum(1 for c in self.calls if c["argv"][0] == head)


def _read_file(path):
    """The text of `path`, or None when it does not exist."""
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def _write_file(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def drafts_issue(*, title=None, body=None, rounds=("pass",), answered=4, needed=3,
                 point="Step 2 names the wrong job", update_comment="Folds the new advisories.",
                 result=True, edit_after=False, exit_status=None):
    """A proposal session that drafts and reviews, as the prompt asks: the
    draft under draft/, one panel file per round (hashed over that round's
    draft) and review/result.json. A "fail" round has one panel point that the
    session confirms; a "pass" round has none. The last round has `answered`
    of at least four members answer and needs `needed`.

    title None keeps draft/title.txt (the issue's title for an update or a
    rereview), else DRAFT_TITLE. body None keeps draft/body.md (else a stock
    body) and adds a line naming every advisory ID in input.json. result False
    leaves result.json out; edit_after changes the body after the last round;
    exit_status is the llm-team exit status that the last round's panel file records."""
    def hook(world, sess):
        work, data = sess["cwd"], sess["input"]
        draft = os.path.join(work, review.DRAFT_DIR)
        title_path = os.path.join(draft, review.TITLE_FILE)
        body_path = os.path.join(draft, review.BODY_FILE)
        final_title = title if title is not None else (_read_file(title_path) or DRAFT_TITLE)
        if body is not None:
            final_body = body
        else:
            final_body = _read_file(body_path) or "Proposed change.\n"
            ids = [i for f in data["findings"] for i in f["ids"]]
            if ids:
                final_body = final_body.rstrip() + "\n\nAdvisories: %s\n" % ", ".join(ids)
        entries = []
        for n, outcome in enumerate(rounds, 1):
            last = n == len(rounds)
            text = final_body if last else final_body.rstrip() + "\n(round %d draft)\n" % n
            count = answered if last else 4
            members = ["m%d" % i for i in range(1, max(count, 4) + 1)]
            answers = {m: review.MemberAnswer("pass", ()) for m in members[:count]}
            team = []
            if outcome == "fail":
                answers[members[0]] = review.MemberAnswer("fail", (point,))
                team.append({"member": members[0], "index": 1, "confirmed": True,
                             "why": "the job list says so"})
            review.write_panel(
                os.path.join(review.round_dir(work, n), review.PANEL_FILE),
                review.Panel(n, review.draft_sha256(final_title, text), needed, answers,
                             tuple(members[count:]),
                             exit_status if last else None))
            entries.append({"round": n, "eng": {"verdict": "pass", "points": []}, "team": team})
        _write_file(title_path, final_title)
        _write_file(body_path, final_body)
        if data["action"] == "update" and update_comment is not None:
            _write_file(os.path.join(draft, review.UPDATE_COMMENT_FILE), update_comment)
        if result:
            _write_file(os.path.join(work, review.REVIEW_DIR, review.RESULT_FILE),
                        json.dumps({"rounds": entries}))
        if edit_after:
            _write_file(body_path, final_body + "\nEdited after the review.\n")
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
