"""gh CLI client. Every call goes through a Runner; failures raise GhError."""
import datetime
import json
import re
from typing import Dict, List, Optional

from inspector.model import IssueStatus

GH_TIMEOUT = 120
MARKER_RE = re.compile(r"<!--\s*inspector-key:\s*(.+?)\s*-->")
_APP_PREFIX = "app/"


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


_STATUS_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
    "{issue(number:$number){state stateReason createdAt lastEditedAt "
    "labels(first:100){nodes{name}}}}}")

_JSON_RUNS = "databaseId,workflowName,status,conclusion,createdAt,url,event"
_JSON_ISSUES = "number,title,labels,updatedAt,author,url"
_JSON_PRS = ("number,title,author,updatedAt,createdAt,headRefName,"
             "closingIssuesReferences,url")


class GitHub:
    def __init__(self, runner):
        self.runner = runner

    def _gh(self, stage, args, input=None, stdout_path=None):
        res = self.runner.run(["gh"] + list(args), input=input,
                              timeout=GH_TIMEOUT, stdout_path=stdout_path)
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
        """Open Dependabot PRs: dicts with number, title and url."""
        prs = self._json("dependabot_prs", [
            "pr", "list", "-R", repo, "--state", "open", "--author", "app/dependabot",
            "--json", "number,title,url", "--limit", "100"])
        try:
            return [{"number": p["number"], "title": p["title"], "url": p["url"]}
                    for p in prs]
        except (KeyError, TypeError):
            raise GhError("dependabot_prs", "unexpected gh output")

    def issue_body(self, repo, n) -> str:
        data = self._json("issue_body", [
            "issue", "view", str(n), "-R", repo, "--json", "body"])
        body = data.get("body") if isinstance(data, dict) else None
        return body if isinstance(body, str) else ""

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

    def failed_log(self, repo, run_id, max_lines=200) -> str:
        out = self._gh("failed_log", [
            "run", "view", str(run_id), "-R", repo, "--log-failed"])
        return "\n".join(out.splitlines()[-max_lines:])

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

    def close_not_planned(self, repo, n, body):
        if body:
            self.comment(repo, n, body)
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
            for key in MARKER_RE.findall(issue.get("body") or ""):
                found.setdefault(key, []).append(issue["number"])
        return {key: sorted(set(nums)) for key, nums in found.items()}

    def marked_issues(self, repo, author) -> Dict[str, int]:
        """The smallest open issue number per marker."""
        return {key: nums[0]
                for key, nums in self.marked_issue_numbers(repo, author).items()}
