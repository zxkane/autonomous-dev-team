import datetime
import json
import os
import re
import subprocess
import sys
import unittest
from unittest import mock

from inspector import github, review, session
from inspector.github import GhError, GitHub
from inspector.model import IssueStatus
from inspector.runner import Result
from fakes import FakeRunner

REPO = "example-org/example-repo"


def ok(obj):
    return Result(0, obj if isinstance(obj, str) else json.dumps(obj), "")


class GitHubTests(unittest.TestCase):
    def test_list_commands_use_exact_gh_arguments(self):
        r = FakeRunner({("gh",): ok([])})
        gh = GitHub(r)
        gh.main_runs(REPO)
        gh.open_issues(REPO)
        gh.open_prs(REPO)
        argvs = [c["argv"] for c in r.calls]
        self.assertEqual(argvs[0], ["gh", "run", "list", "-R", REPO, "--branch", "main",
                                    "--limit", "100", "--json",
                                    "databaseId,workflowName,status,conclusion,createdAt,url,event"])
        self.assertEqual(argvs[1][:8], ["gh", "issue", "list", "-R", REPO, "--state", "open", "--limit"])
        self.assertEqual(argvs[1][-1], "number,title,labels,updatedAt,author,url")
        self.assertEqual(argvs[2][-1], "number,title,author,updatedAt,createdAt,headRefName,"
                                       "closingIssuesReferences,url")

    def test_gh_failure_raises_gh_error_with_stage(self):
        r = FakeRunner({("gh", "run"): Result(1, "", "HTTP 502: bad gateway\nmore\n")})
        with self.assertRaises(GhError) as cm:
            GitHub(r).main_runs(REPO)
        self.assertEqual(cm.exception.stage, "main_runs")
        self.assertEqual(cm.exception.message, "HTTP 502: bad gateway")

    def test_invalid_json_is_gh_error(self):
        r = FakeRunner({("gh",): Result(0, "<html>", "")})
        with self.assertRaises(GhError):
            GitHub(r).open_issues(REPO)

    def test_comments_flatten_pages(self):
        pages = [[{"id": 1}, {"id": 2}], [{"id": 3}]]
        r = FakeRunner({("gh", "api"): ok(pages)})
        self.assertEqual([c["id"] for c in GitHub(r).comments(REPO, 4)], [1, 2, 3])
        self.assertEqual(r.calls[0]["argv"], ["gh", "api", "--paginate", "--slurp",
                                              "repos/%s/issues/4/comments" % REPO])

    def test_failed_log_returns_the_whole_log(self):
        text = "\n".join("line%d" % i for i in range(500)) + "\n"
        r = FakeRunner({("gh", "run", "view"): ok(text)})
        self.assertEqual(GitHub(r).failed_log(REPO, 99, "/work/run/gh-cache-x"), text)
        self.assertEqual(r.calls[0]["argv"], ["gh", "run", "view", "99", "-R", REPO, "--log-failed"])

    def test_failed_log_keeps_gh_cache_in_the_given_directory(self):
        # gh keeps the run's log archive in its cache directory; the caller
        # removes this one after the call.
        r = FakeRunner({("gh", "run", "view"): ok("x\n")})
        with mock.patch.dict(os.environ, {"KEEP_ME": "yes"}):
            GitHub(r).failed_log(REPO, 99, "/work/run/gh-cache-x")
        env = r.calls[0]["env"]
        self.assertEqual((env.get("XDG_CACHE_HOME"), env.get("TMPDIR")),
                         ("/work/run/gh-cache-x", "/work/run/gh-cache-x"))
        self.assertEqual(env.get("KEEP_ME"), "yes", "the host's own environment is kept")

    def test_issue_status_parses_graphql(self):
        body = {"data": {"repository": {"issue": {
            "state": "CLOSED", "stateReason": "NOT_PLANNED",
            "createdAt": "2026-12-01T01:02:03Z", "lastEditedAt": None,
            "labels": {"nodes": [{"name": "proposal"}, {"name": "x"}]}}}}}
        r = FakeRunner({("gh", "api", "graphql"): ok(body)})
        st = GitHub(r).issue_status(REPO, 12)
        self.assertEqual((st.state, st.state_reason, st.labels),
                         ("CLOSED", "NOT_PLANNED", ("proposal", "x")))
        self.assertIsNone(st.last_edited_at)
        self.assertEqual(st.created_at.isoformat(), "2026-12-01T01:02:03+00:00")
        self.assertIsInstance(st, IssueStatus)
        argv = r.calls[0]["argv"]
        self.assertIn("owner=example-org", argv)
        self.assertIn("name=example-repo", argv)
        self.assertIn("number=12", argv)

    def test_issue_status_missing_issue(self):
        r = FakeRunner({("gh", "api", "graphql"): ok({"data": {"repository": {"issue": None}}})})
        with self.assertRaises(GhError):
            GitHub(r).issue_status(REPO, 12)

    def test_edit_labels_and_noop(self):
        r = FakeRunner({("gh", "issue", "edit"): ok("")})
        gh = GitHub(r)
        gh.edit_labels(REPO, 3, ["a", "b"], ["c"])
        gh.edit_labels(REPO, 3, [], [])
        self.assertEqual(len(r.calls), 1)
        self.assertEqual(r.calls[0]["argv"], ["gh", "issue", "edit", "3", "-R", REPO,
                                              "--add-label", "a", "--add-label", "b",
                                              "--remove-label", "c"])

    def test_comment_body_goes_through_stdin(self):
        r = FakeRunner({("gh", "issue", "comment"): ok("")})
        GitHub(r).comment(REPO, 3, "secret-ish body")
        call = r.calls[0]
        self.assertEqual(call["argv"], ["gh", "issue", "comment", "3", "-R", REPO, "--body-file", "-"])
        self.assertEqual(call["input"], "secret-ish body")
        self.assertNotIn("secret-ish body", " ".join(call["argv"]))

    def test_close_not_planned_only_closes(self):
        # The caller comments after the close (P8), so this posts no comment.
        r = FakeRunner({("gh", "issue"): ok("")})
        GitHub(r).close_not_planned(REPO, 3)
        self.assertEqual([c["argv"] for c in r.calls], [
            ["gh", "issue", "close", "3", "-R", REPO, "--reason", "not planned"]])

    def test_close_not_planned_failure_raises(self):
        r = FakeRunner({("gh", "issue", "close"): Result(1, "", "nope")})
        with self.assertRaises(GhError) as cm:
            GitHub(r).close_not_planned(REPO, 3)
        self.assertEqual(cm.exception.stage, "close_not_planned")

    def test_tarball_streams_to_file(self):
        r = FakeRunner({("gh", "api"): ok("")})
        GitHub(r).tarball(REPO, "/tmp/x.tgz")
        self.assertEqual(r.calls[0]["argv"], ["gh", "api", "repos/%s/tarball/main" % REPO])
        self.assertEqual(r.calls[0]["stdout_path"], "/tmp/x.tgz")

    def test_marked_issues_filters_author_and_normalizes(self):
        issues = [
            {"number": 1, "author": {"login": "app/example-bot"},
             "body": "text\n<!-- inspector-key: cve:abc -->\n"},
            {"number": 2, "author": {"login": "example-owner"},
             "body": "<!-- inspector-key: cve:other -->"},
            {"number": 3, "author": {"login": "app/example-bot"}, "body": "no marker"},
            {"number": 4, "author": {"login": "app/example-bot"},
             "body": "<!--inspector-key: ci:x:CI-->"},
        ]
        r = FakeRunner({("gh", "issue", "list"): ok(issues)})
        found = GitHub(r).marked_issues(REPO, "example-bot[bot]")
        self.assertEqual(found, {"cve:abc": 1, "ci:x:CI": 4})
        self.assertIn("number,author,body", r.calls[0]["argv"])

    def test_marked_issues_keep_the_smallest_number(self):
        issues = [  # gh lists newest first
            {"number": 9, "author": {"login": "app/example-bot"},
             "body": "<!-- inspector-key: ci:x:CI -->"},
            {"number": 3, "author": {"login": "app/example-bot"},
             "body": "<!-- inspector-key: ci:x:CI -->\n<!-- inspector-key: cve:y -->"},
            {"number": 5, "author": {"login": "app/example-bot"},
             "body": "<!-- inspector-key: ci:x:CI -->"},
        ]
        r = FakeRunner({("gh", "issue", "list"): ok(issues)})
        gh = GitHub(r)
        self.assertEqual(gh.marked_issues(REPO, "example-bot[bot]"), {"ci:x:CI": 3, "cve:y": 3})
        self.assertEqual(gh.marked_issue_numbers(REPO, "example-bot[bot]"),
                         {"ci:x:CI": [3, 5, 9], "cve:y": [3]})

    def test_dependabot_prs_command_and_fields(self):
        prs = [{"number": 4, "title": "Bump x", "url": "https://example.test/pr/4",
                "createdAt": "2026-12-01T00:00:00Z", "author": {"login": "app/dependabot"}}]
        r = FakeRunner({("gh", "pr", "list"): ok(prs)})
        self.assertEqual(GitHub(r).dependabot_prs(REPO),
                         [{"number": 4, "title": "Bump x", "url": "https://example.test/pr/4",
                           "created_at": "2026-12-01T00:00:00Z"}])
        self.assertEqual(r.calls[0]["argv"], [
            "gh", "pr", "list", "-R", REPO, "--state", "open", "--author", "app/dependabot",
            "--json", "number,title,url,createdAt", "--limit", "100"])

    def test_merged_prs_command_uses_the_utc_date_of_since(self):
        prs = [{"number": 4, "mergedAt": "2026-12-06T00:00:00Z"}]
        r = FakeRunner({("gh", "pr", "list"): ok(prs)})
        since = datetime.datetime(2026, 12, 5, 23, 30, tzinfo=datetime.timezone(
            datetime.timedelta(hours=-2)))  # 01:30 UTC on the 6th
        self.assertEqual(GitHub(r).merged_prs(REPO, since), prs)
        self.assertEqual(r.calls[0]["argv"], [
            "gh", "pr", "list", "-R", REPO, "--state", "merged", "--search",
            "merged:>=2026-12-06", "--limit", "1000", "--json",
            "number,author,headRefName,mergedAt,closingIssuesReferences,url"])

    def test_runs_since_command(self):
        r = FakeRunner({("gh", "run", "list"): ok([])})
        GitHub(r).runs_since(REPO, datetime.datetime(2026, 12, 5, tzinfo=datetime.timezone.utc))
        self.assertEqual(r.calls[0]["argv"], [
            "gh", "run", "list", "-R", REPO, "--branch", "main", "--created", ">=2026-12-05",
            "--limit", "1000", "--json",
            "databaseId,workflowName,status,conclusion,createdAt,url,event"])

    def test_issues_since_command(self):
        r = FakeRunner({("gh", "issue", "list"): ok([])})
        GitHub(r).issues_since(REPO, datetime.datetime(2026, 12, 5, tzinfo=datetime.timezone.utc))
        self.assertEqual(r.calls[0]["argv"], [
            "gh", "issue", "list", "-R", REPO, "--state", "all", "--search",
            "updated:>=2026-12-05", "--limit", "1000", "--json", "number,labels,updatedAt"])

    def test_since_lists_must_be_lists(self):
        since = datetime.datetime(2026, 12, 5, tzinfo=datetime.timezone.utc)
        r = FakeRunner({("gh",): ok({"oops": 1})})
        for call in (GitHub(r).merged_prs, GitHub(r).runs_since, GitHub(r).issues_since):
            with self.assertRaises(GhError):
                call(REPO, since)

    def test_label_history_one_aliased_query_per_fifty_numbers(self):
        def reply(numbers):
            out = {}
            for n in numbers:
                out["i%d" % n] = None if n == 99 else {"timelineItems": {"nodes": [
                    {"createdAt": "2026-12-01T00:00:0%dZ" % (n % 10), "label": {"name": "autonomous"}},
                    {"createdAt": "2026-12-02T00:00:00Z", "label": {"name": "stalled"}}]}}
            return ok({"data": {"repository": out}})

        numbers = list(range(1, 52)) + [99]
        calls = []

        class Seq(FakeRunner):
            def run(self, argv, **kw):
                super().run(argv, **kw)
                calls.append(argv)
                query = next(a for a in argv if a.startswith("query="))
                return reply([int(x) for x in re.findall(r"i(\d+): issue", query)])

        history = GitHub(Seq()).label_history(REPO, numbers)
        self.assertEqual(len(calls), 2)  # 53 numbers: 50 + 3
        query = next(a for a in calls[0] if a.startswith("query="))
        self.assertIn("i1: issue(number: 1)", query)
        self.assertIn("timelineItems(itemTypes: [LABELED_EVENT], first: 100)", query)
        self.assertIn("... on LabeledEvent { createdAt label { name } }", query)
        self.assertIn("owner=example-org", calls[0])
        self.assertIn("name=example-repo", calls[0])
        self.assertEqual(history[3], [("autonomous", "2026-12-01T00:00:03Z"),
                                      ("stalled", "2026-12-02T00:00:00Z")])
        self.assertEqual(history[99], [])  # a null issue
        self.assertEqual(sorted(history), sorted(numbers))

    def test_label_history_refuses_a_non_integer_number(self):
        with self.assertRaises(ValueError):
            GitHub(FakeRunner()).label_history(REPO, [1, "2) { x }"])
        with self.assertRaises(ValueError):
            GitHub(FakeRunner()).label_history(REPO, [True])

    def test_label_history_without_numbers_makes_no_call(self):
        r = FakeRunner()
        self.assertEqual(GitHub(r).label_history(REPO, []), {})
        self.assertEqual(r.calls, [])

    def test_label_history_unexpected_shape_is_gh_error(self):
        for body in ({"data": {"repository": {}}}, {"data": None}, {"errors": []},
                     {"data": {"repository": {"i4": {"timelineItems": {"nodes": [{"x": 1}]}}}}},
                     {"data": {"repository": {"i4": {"timelineItems": {}}}}}):
            r = FakeRunner({("gh", "api", "graphql"): ok(body)})
            with self.assertRaises(GhError) as cm:
                GitHub(r).label_history(REPO, [4])
            self.assertEqual(cm.exception.stage, "label_history")

    def test_issue_body_command_and_result(self):
        r = FakeRunner({("gh", "issue", "view"): ok({"body": "text"})})
        self.assertEqual(GitHub(r).issue_body(REPO, 7), "text")
        self.assertEqual(r.calls[0]["argv"], [
            "gh", "issue", "view", "7", "-R", REPO, "--json", "body"])
        r = FakeRunner({("gh", "issue", "view"): ok({"body": None})})
        self.assertEqual(GitHub(r).issue_body(REPO, 7), "")
        r = FakeRunner({("gh", "issue", "view"): Result(1, "", "gone\n")})
        with self.assertRaises(GhError) as cm:
            GitHub(r).issue_body(REPO, 7)
        self.assertEqual(cm.exception.stage, "issue_body")

    def test_dependabot_prs_failure_is_gh_error(self):
        r = FakeRunner({("gh", "pr", "list"): Result(1, "", "HTTP 502\n")})
        with self.assertRaises(GhError) as cm:
            GitHub(r).dependabot_prs(REPO)
        self.assertEqual(cm.exception.stage, "dependabot_prs")

    def test_normalize_login(self):
        self.assertEqual(github.normalize_login("app/example-bot"), "example-bot[bot]")
        self.assertEqual(github.normalize_login("example-bot[bot]"), "example-bot[bot]")
        self.assertEqual(github.normalize_login("example-owner"), "example-owner")
        self.assertEqual(github.normalize_login("app/"), "app/")


class IssueWriteTests(unittest.TestCase):
    def test_create_issue_argv_stdin_and_number(self):
        url = "https://github.com/%s/issues/77\n" % REPO
        r = FakeRunner({("gh", "issue", "create"): Result(0, "Creating...\n" + url, "")})
        n = GitHub(r).create_issue(REPO, "A title", "the body", ["proposal", "x"])
        self.assertEqual(n, 77)
        call = r.calls[0]
        self.assertEqual(call["argv"], [
            "gh", "issue", "create", "-R", REPO, "--title", "A title", "--body-file", "-",
            "--label", "proposal", "--label", "x"])
        self.assertEqual(call["input"], "the body")

    def test_create_issue_without_labels_passes_none(self):
        url = "https://github.com/%s/issues/5" % REPO
        r = FakeRunner({("gh",): Result(0, url, "")})
        GitHub(r).create_issue(REPO, "t", "b", [])
        self.assertFalse("--label" in r.calls[0]["argv"], "no --label expected")

    def test_create_issue_url_case_insensitive_and_last_wins(self):
        out = ("https://github.com/Other/Repo/issues/1\n"
               "https://github.com/%s/issues/9\n" % REPO.upper())
        r = FakeRunner({("gh",): Result(0, out, "")})
        self.assertEqual(GitHub(r).create_issue(REPO, "t", "b", ["l"]), 9)

    def test_create_issue_without_url_raises(self):
        r = FakeRunner({("gh",): Result(0, "done, no link\n", "")})
        with self.assertRaises(GhError) as cm:
            GitHub(r).create_issue(REPO, "t", "b", ["l"])
        self.assertEqual(cm.exception.stage, "create")

    def test_create_issue_gh_failure(self):
        r = FakeRunner({("gh",): Result(1, "", "boom\n")})
        with self.assertRaises(GhError) as cm:
            GitHub(r).create_issue(REPO, "t", "b", ["l"])
        self.assertEqual(cm.exception.stage, "create")

    def test_edit_issue(self):
        r = FakeRunner({("gh",): Result(0, "", "")})
        GitHub(r).edit_issue(REPO, 12, "New", "new body")
        call = r.calls[0]
        self.assertEqual(call["argv"], ["gh", "issue", "edit", "12", "-R", REPO,
                                        "--title", "New", "--body-file", "-"])
        self.assertEqual(call["input"], "new body")

    def test_issue_text(self):
        r = FakeRunner({("gh", "issue", "view"): ok({"title": "T", "body": "B"})})
        self.assertEqual(GitHub(r).issue_text(REPO, 4), ("T", "B"))
        self.assertEqual(r.calls[0]["argv"], ["gh", "issue", "view", "4", "-R", REPO,
                                              "--json", "title,body"])

    def test_issue_text_null_body_and_bad_output(self):
        r = FakeRunner({("gh",): ok({"title": "T", "body": None})})
        self.assertEqual(GitHub(r).issue_text(REPO, 4), ("T", ""))
        r = FakeRunner({("gh",): ok([1])})
        with self.assertRaises(GhError):
            GitHub(r).issue_text(REPO, 4)


class TokenEnvTests(unittest.TestCase):
    def test_token_env_replaces_host_credentials(self):
        stale = {"GITHUB_TOKEN": "x", "GH_HOST": "h", "GH_REPO": "r",
                 "GH_ENTERPRISE_TOKEN": "e", "GITHUB_ENTERPRISE_TOKEN": "e2",
                 "GH_TOKEN": "old", "KEEP_ME": "yes"}
        with mock.patch.dict(os.environ, stale):
            r = FakeRunner({("gh",): ok([])})
            GitHub(r, "tok123").open_issues(REPO)
        env = r.calls[0]["env"]
        self.assertEqual(env.get("GH_TOKEN"), "tok123")
        self.assertFalse("GITHUB_TOKEN" in env, "GITHUB_TOKEN must be removed")
        for name in session.GH_HOST_NAMES:
            self.assertFalse(name in env, "%s must be removed" % name)
        self.assertEqual(env.get("KEEP_ME"), "yes")

    def test_env_built_at_each_call(self):
        r = FakeRunner({("gh",): ok([])})
        gh = GitHub(r, "tok")
        with mock.patch.dict(os.environ, {"LATE_VAR": "1"}):
            gh.open_issues(REPO)
        gh.open_issues(REPO)
        self.assertEqual(r.calls[0]["env"].get("LATE_VAR"), "1")
        self.assertFalse("LATE_VAR" in r.calls[1]["env"], "env is rebuilt per call")

    def test_no_token_means_no_env(self):
        r = FakeRunner({("gh",): ok([])})
        GitHub(r).open_issues(REPO)
        self.assertIsNone(r.calls[0]["env"])


_OLD_MARKER_RE = re.compile(r"<!--\s*inspector-key:\s*(.+?)\s*-->")
_SCAN = (
    "import sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from inspector import github, review\n"
    "text = sys.stdin.read()\n"
    "print(github.marker_keys(text))\n"
    "print(len(review.strip_key(text)))\n"
)
_SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(github.__file__)))


class MarkerScanTests(unittest.TestCase):
    def scan(self, text, timeout=10):
        done = subprocess.run([sys.executable, "-I", "-c", _SCAN, _SCRIPTS],
                              input=text, capture_output=True, text=True, timeout=timeout)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.splitlines()[0]

    def test_a_long_run_of_padding_does_not_stall_the_scan(self):
        head = "<!-- inspector-key:"
        for name, text, keys in (
                ("spaces", head + " " * 60000, "[]"),
                ("repeats", ("<!-- inspector-key: a " * 3000)[:60000], "[]"),
                ("openers before one marker",
                 "<!-- inspector-key: " * 3000 + "<!-- inspector-key: k -->", "['k']")):
            with self.subTest(name):
                self.assertEqual(self.scan(text), keys)

    def test_the_scan_agrees_with_the_old_pattern_on_one_line_markers(self):
        for name, text in (
                ("spaces", "<!-- inspector-key: ci:o/r:CI -->"),
                ("no padding", "<!--inspector-key:ci:o/r:CI-->"),
                ("tabs", "<!--\tinspector-key:\tci:o/r:CI\t-->"),
                ("double hyphen", "<!-- inspector-key: ci:o/my--repo:x --y -->"),
                ("text around", "## Heading <!-- inspector-key: k --> tail\nnext"),
                ("two markers", "a <!-- inspector-key: a -->\nb <!-- inspector-key: b -->"),
                ("crlf", "x\r\n<!-- inspector-key: cve:o/r -->\r\ny\r\n")):
            with self.subTest(name):
                old = [k.strip() for k in _OLD_MARKER_RE.findall(text)]
                self.assertEqual(github.marker_keys(text), old)
                self.assertTrue(old)

    def test_a_key_may_hold_a_greater_than_sign(self):
        # an earlier inspector wrote such keys, e.g. from a workflow name
        text = "intro\n<!-- inspector-key: ci:o/r:Build > Test -->\nend\n"
        self.assertEqual(github.marker_keys(text), ["ci:o/r:Build > Test"])
        self.assertEqual(review.strip_key(text), "intro\nend\n")

    def test_a_marker_without_a_key_is_ignored(self):
        self.assertEqual(github.marker_keys("<!-- inspector-key:   -->"), [])
        self.assertEqual(github.marker_keys("<!-- inspector-key:\t-->"), [])
        self.assertEqual(review.strip_key("a <!-- inspector-key:   --> b"),
                         "a <!-- inspector-key:   --> b")

    def test_a_marker_opener_inside_another_comment_does_not_hide_the_marker(self):
        self.assertEqual(github.marker_keys("<!--> <!-- inspector-key: k -->"), ["k"])

    def test_an_unterminated_marker_does_not_hide_a_marker_on_a_later_line(self):
        self.assertEqual(github.marker_keys("<!-- inspector-key: a\n<!-- inspector-key: k -->"),
                         ["k"])
        self.assertEqual(github.marker_keys("<!-- inspector-key: a\nb -->\n"
                                            "<!-- inspector-key: k -->"), ["k"])


if __name__ == "__main__":
    unittest.main()
