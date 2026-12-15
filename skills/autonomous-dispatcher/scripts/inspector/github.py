"""gh CLI client. Every call goes through a Runner; failures raise GhError."""
import datetime
import json
import os
import re
from typing import Dict, List, Optional, Tuple

from inspector.model import IssueStatus
from inspector.session import GH_HOST_NAMES

GH_TIMEOUT = 120
# A key marker sits on one line, padded only with spaces and tabs. The key is
# what is left after stripping that padding (marker_keys). Nothing in the
# pattern can split the same text two ways, and a candidate's scan stops at
# the next "<", so a scan takes linear time. A ">" in a key is read (an
# earlier inspector wrote such keys); key_refusal still refuses it in new ones.
MARKER_RE = re.compile(r"<!--[ \t]*inspector-key:([^<\r\n]*?)-->")
_APP_PREFIX = "app/"


def marker_keys(text: str) -> List[str]:
    """The keys of the markers in `text`, without their padding; a marker with
    no key is no marker."""
    keys = [raw.strip(" \t") for raw in MARKER_RE.findall(text)]
    return [k for k in keys if k]


class GhError(Exception):
    def __init__(self, stage: str, message: str):
        super().__init__("%s: %s" % (stage, message))
        self.stage = stage
        self.message = message


def normalize_login(login: str) -> str:
    """`gh ... --json` renders an App author as app/<slug>; REST says <slug>[bot]."""
    if isinstance(login, str) and login.startswith(_APP_PREFIX) and len(login) > len(_APP_PREFIX):
        return login[len(_APP_PREFIX):] + "[bot]"
    return login


def parse_time(text: Optional[str]) -> Optional[datetime.datetime]:
    if not text:
        return None
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def _utc_date(when: datetime.datetime) -> str:
    return when.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d")


_STATUS_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
    "{issue(number:$number){state stateReason createdAt lastEditedAt "
    "labels(first:100){nodes{name}}}}}")

_JSON_RUNS = "databaseId,workflowName,status,conclusion,createdAt,url,event"
_JSON_MERGED = "number,author,headRefName,mergedAt,closingIssuesReferences,url"
_JSON_ISSUES_SINCE = "number,labels,updatedAt"
_HISTORY_CHUNK = 50
_JSON_ISSUES = "number,title,labels,updatedAt,author,url"
_JSON_PRS = ("number,title,author,updatedAt,createdAt,headRefName,"
             "closingIssuesReferences,url")


class GitHub:
    def __init__(self, runner, token: Optional[str] = None):
        """With a token, every gh call authenticates as that token (the App
        that writes issues); without one it uses the host's own gh login."""
        self.runner = runner
        self._token = token

    def _env(self) -> Optional[Dict[str, str]]:
        if not self._token:
            return None
        env = dict(os.environ)
        env.pop("GITHUB_TOKEN", None)
        for name in GH_HOST_NAMES:
            env.pop(name, None)
        env["GH_TOKEN"] = self._token
        return env

    def _gh(self, stage, args, input=None, stdout_path=None, extra_env=None):
        env = self._env()
        if extra_env:
            env = dict(os.environ if env is None else env)
            env.update(extra_env)
        res = self.runner.run(["gh"] + list(args), input=input,
                              timeout=GH_TIMEOUT, stdout_path=stdout_path, env=env)
        if res.returncode != 0:
            lines = (res.stderr or "").strip().splitlines()
            raise GhError(stage, lines[0] if lines else "exit %d" % res.returncode)
        return res.stdout

    def _json(self, stage, args):
        out = self._gh(stage, args)
        try:
            return json.loads(out)
        except ValueError:
            raise GhError(stage, "invalid JSON from gh")

    def main_runs(self, repo):
        return self._json("main_runs", [
            "run", "list", "-R", repo, "--branch", "main", "--limit", "100",
            "--json", _JSON_RUNS])

    def open_issues(self, repo):
        return self._json("open_issues", [
            "issue", "list", "-R", repo, "--state", "open", "--limit", "200",
            "--json", _JSON_ISSUES])

    def open_prs(self, repo):
        return self._json("open_prs", [
            "pr", "list", "-R", repo, "--state", "open", "--limit", "200",
            "--json", _JSON_PRS])

    def dependabot_prs(self, repo) -> List[dict]:
        """Open Dependabot PRs: dicts with number, title, url and created_at."""
        prs = self._json("dependabot_prs", [
            "pr", "list", "-R", repo, "--state", "open", "--author", "app/dependabot",
            "--json", "number,title,url,createdAt", "--limit", "100"])
        try:
            return [{"number": p["number"], "title": p["title"], "url": p["url"],
                     "created_at": p.get("createdAt")} for p in prs]
        except (KeyError, TypeError, AttributeError):
            raise GhError("dependabot_prs", "unexpected gh output")

    def _json_list(self, stage, args) -> List[dict]:
        data = self._json(stage, args)
        if not isinstance(data, list):
            raise GhError(stage, "unexpected gh output")
        return data

    def merged_prs(self, repo, since) -> List[dict]:
        """PRs merged on or after the UTC date of `since`; the caller filters
        by the exact time."""
        return self._json_list("merged_prs", [
            "pr", "list", "-R", repo, "--state", "merged", "--search",
            "merged:>=%s" % _utc_date(since), "--limit", "1000", "--json", _JSON_MERGED])

    def runs_since(self, repo, since) -> List[dict]:
        """Runs on main created on or after the UTC date of `since`."""
        return self._json_list("runs_since", [
            "run", "list", "-R", repo, "--branch", "main", "--created",
            ">=%s" % _utc_date(since), "--limit", "1000", "--json", _JSON_RUNS])

    def issues_since(self, repo, since) -> List[dict]:
        """Issues (any state) updated on or after the UTC date of `since`."""
        return self._json_list("issues_since", [
            "issue", "list", "-R", repo, "--state", "all", "--search",
            "updated:>=%s" % _utc_date(since), "--limit", "1000", "--json", _JSON_ISSUES_SINCE])

    def label_history(self, repo, numbers) -> Dict[int, List[Tuple[str, str]]]:
        """(label name, createdAt) of every LABELED_EVENT, in timeline order,
        per issue number. A number that is not an issue gives []."""
        numbers = list(dict.fromkeys(numbers))
        for n in numbers:
            if not isinstance(n, int) or isinstance(n, bool):
                raise ValueError("issue numbers must be integers")
        owner, _, name = repo.partition("/")
        out = {}  # type: Dict[int, List[Tuple[str, str]]]
        for start in range(0, len(numbers), _HISTORY_CHUNK):
            chunk = numbers[start:start + _HISTORY_CHUNK]
            aliases = " ".join(
                "i%d: issue(number: %d) { timelineItems(itemTypes: [LABELED_EVENT], first: 100) "
                "{ nodes { ... on LabeledEvent { createdAt label { name } } } } }" % (n, n)
                for n in chunk)
            query = ("query($owner:String!,$name:String!){repository(owner:$owner,name:$name)"
                     "{ %s }}" % aliases)
            data = self._json("label_history", [
                "api", "graphql", "-f", "query=" + query, "-f", "owner=" + owner,
                "-f", "name=" + name])
            try:
                repository = data["data"]["repository"]
                for n in chunk:
                    issue = repository["i%d" % n]
                    out[n] = [] if issue is None else [
                        (node["label"]["name"], node["createdAt"])
                        for node in issue["timelineItems"]["nodes"]]
            except (KeyError, TypeError):
                raise GhError("label_history", "unexpected GraphQL response")
        return out

    def issue_body(self, repo, n) -> str:
        data = self._json("issue_body", [
            "issue", "view", str(n), "-R", repo, "--json", "body"])
        body = data.get("body") if isinstance(data, dict) else None
        return body if isinstance(body, str) else ""

    def issue_text(self, repo, n) -> Tuple[str, str]:
        data = self._json("issue_text", [
            "issue", "view", str(n), "-R", repo, "--json", "title,body"])
        if not isinstance(data, dict):
            raise GhError("issue_text", "unexpected gh output")
        title, body = data.get("title"), data.get("body")
        return (title if isinstance(title, str) else "",
                body if isinstance(body, str) else "")

    def create_issue(self, repo, title, body, labels) -> int:
        """Create an issue (body on stdin) and return its number."""
        args = ["issue", "create", "-R", repo, "--title", title, "--body-file", "-"]
        for label in labels:
            args += ["--label", label]
        out = self._gh("create", args, input=body)
        found = re.findall(r"https://github\.com/%s/issues/(\d+)" % re.escape(repo), out,
                           re.IGNORECASE)
        if not found:
            raise GhError("create", "no issue URL in the gh output")
        return int(found[-1])

    def edit_issue(self, repo, n, title, body) -> None:
        self._gh("edit", ["issue", "edit", str(n), "-R", repo, "--title", title,
                          "--body-file", "-"], input=body)

    def comments(self, repo, n):
        pages = self._json("comments", [
            "api", "--paginate", "--slurp", "repos/%s/issues/%d/comments" % (repo, n)])
        out = []
        for page in pages:
            if isinstance(page, list):
                out.extend(page)
            else:
                out.append(page)
        return out

    def failed_log(self, repo, run_id, cache_dir) -> str:
        """The log of a run's failed jobs, as `gh run view --log-failed` prints
        it (cilog cleans it). gh keeps the run's log archive in its cache
        directory, so the call runs with XDG_CACHE_HOME and TMPDIR at
        cache_dir, which the caller removes."""
        return self._gh("failed_log", ["run", "view", str(run_id), "-R", repo, "--log-failed"],
                        extra_env={"XDG_CACHE_HOME": cache_dir, "TMPDIR": cache_dir})

    def issue_status(self, repo, n) -> IssueStatus:
        owner, _, name = repo.partition("/")
        data = self._json("issue_status", [
            "api", "graphql", "-f", "query=" + _STATUS_QUERY,
            "-f", "owner=" + owner, "-f", "name=" + name, "-F", "number=%d" % n])
        try:
            issue = data["data"]["repository"]["issue"]
            if issue is None:
                raise KeyError("issue")
            return IssueStatus(
                state=issue["state"], state_reason=issue.get("stateReason"),
                labels=tuple(x["name"] for x in issue["labels"]["nodes"]),
                last_edited_at=parse_time(issue.get("lastEditedAt")),
                created_at=parse_time(issue.get("createdAt")))
        except (KeyError, TypeError, ValueError):
            raise GhError("issue_status", "unexpected GraphQL response")

    def edit_labels(self, repo, n, add, remove):
        args = ["issue", "edit", str(n), "-R", repo]
        for label in add:
            args += ["--add-label", label]
        for label in remove:
            args += ["--remove-label", label]
        if len(args) > 5:
            self._gh("edit_labels", args)

    def comment(self, repo, n, body):
        self._gh("comment", ["issue", "comment", str(n), "-R", repo,
                             "--body-file", "-"], input=body)

    def close_not_planned(self, repo, n):
        """Close issue n as not planned. A caller that explains the close
        comments after it, so the comment never claims a close that failed."""
        self._gh("close_not_planned", [
            "issue", "close", str(n), "-R", repo, "--reason", "not planned"])

    def tarball(self, repo, dest_file):
        self._gh("tarball", ["api", "repos/%s/tarball/main" % repo],
                 stdout_path=dest_file)

    def marked_issue_numbers(self, repo, author) -> Dict[str, List[int]]:
        """Every open issue number per inspector-key marker, ascending."""
        issues = self._json("marked_issues", [
            "issue", "list", "-R", repo, "--state", "open", "--limit", "200",
            "--json", "number,author,body"])
        want = normalize_login(author)
        found = {}  # type: Dict[str, List[int]]
        for issue in issues:
            if normalize_login((issue.get("author") or {}).get("login", "")) != want:
                continue
            for key in marker_keys(issue.get("body") or ""):
                found.setdefault(key, []).append(issue["number"])
        return {key: sorted(set(nums)) for key, nums in found.items()}

    def marked_issues(self, repo, author) -> Dict[str, int]:
        """The smallest open issue number per marker."""
        return {key: nums[0]
                for key, nums in self.marked_issue_numbers(repo, author).items()}
