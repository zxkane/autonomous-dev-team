import io
import os
import shlex
import tarfile
import tempfile
import types
import unittest

from inspector import daily, messages, proposal_flow, review
from inspector.runner import Deps
from world import ALPHA, BETA, NOW, JobCase, ci_run, drafts_issue


class SessionSetupTests(JobCase):
    """What a proposal session is given: no GitHub writes, and a panel config
    it cannot change."""

    def run_daily(self):
        deps = Deps(self.world, self.http_post, lambda: NOW)
        self.assertEqual(daily.run_daily(self.cfg, deps, NOW, False), 0)

    def test_guard_config_has_no_write_repos(self):
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.world.on_session = drafts_issue()
        self.run_daily()
        sess = self.world.sessions[0]
        self.assertTrue(sess["guard_path"].endswith(os.sep + "guard-0.json"))
        self.assertEqual(sess["guard"]["write_repos"], [])
        self.assertEqual(sess["guard"]["allowed_labels"], [])
        self.assertEqual(sess["guard"]["write_dirs"], [sess["cwd"]])

    def test_panel_config_outside_workdir_and_purged(self):
        # alpha is private, beta public: alpha's session runs first
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.world.runs[BETA] = [ci_run(BETA)]
        seen = []

        def look(world, sess):
            work, name = os.path.split(sess["cwd"])
            panel = os.path.join(work, "panel-%s.json" % name.rsplit("-", 1)[1])
            seen.append((sess["input"]["repo"], name, os.path.isfile(panel),
                         proposal_flow.inside(panel, sess["cwd"]),
                         os.path.exists(os.path.join(work, "panel-0.json")),
                         review.load_panel_config(panel),
                         oct(os.stat(panel).st_mode & 0o777)))
            drafts_issue()(world, sess)

        self.world.on_session = look
        self.run_daily()
        self.assertEqual([s[:5] for s in seen], [(ALPHA, "session-0", True, False, True),
                                                 (BETA, "session-1", True, False, False)])
        self.assertEqual(seen[0][5], review.PanelConfig(
            workdir=self.world.sessions[0]["cwd"], llm_team="/s/llm_team.sh",
            team_config="/s/team.yaml", team="inspector", timeout_seconds=900, min_responders=3,
            repo=ALPHA, action="create"))
        self.assertEqual(seen[1][5].repo, BETA)
        self.assertEqual(seen[0][6], "0o600")

    def test_session_dir_made_before_its_session_stops_the_sessions(self):
        # alpha is private and runs first; its session also leaves a reviewed
        # draft where the next session's directory goes.
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.world.runs[BETA] = [ci_run(BETA)]

        def plant(world, sess):
            drafts_issue()(world, sess)
            planted = os.path.join(os.path.dirname(sess["cwd"]), "session-1")
            os.makedirs(planted)
            drafts_issue(title="Planted draft")(world, dict(sess, cwd=planted))
            world.on_session = None

        self.world.on_session = plant
        self.run_daily()
        self.assertEqual(len(self.world.sessions), 1)
        self.assertEqual([c[0] for c in self.world.created], [ALPHA])
        self.assertEqual(self.runs()[-1].get("session_error"), "config")
        self.assertTrue(any(messages.sessions_stopped("config") in t for t in self.texts()),
                        "the report says that the proposal sessions did not run")

    def test_prompt_names_review_commands(self):
        self.world.runs[ALPHA] = [ci_run(ALPHA)]
        self.world.on_session = drafts_issue()
        self.run_daily()
        sess = self.world.sessions[0]
        prompt = sess["argv"][sess["argv"].index("-p") + 1]
        panel = os.path.join(os.path.dirname(sess["cwd"]), "panel-0.json")
        for n in (1, 2):
            self.assertIn("round %d: python3 -I %s %s %d" % (
                n, shlex.quote(proposal_flow.TEAM_SCRIPT), shlex.quote(panel), n), prompt)


class KeyTests(unittest.TestCase):
    """What may go into an issue's key line."""

    def refusal(self, key, public=False):
        return proposal_flow.key_refusal(key, repo="example-org/one", public=public,
                                         deny_patterns=["secret-word"], secrets=["s3cr3t-value"])

    def test_key_refusal_accepts_the_keys_the_inspector_makes(self):
        for key in ("ci:example-org/one:CI", "ci:example-org/one:Build & test (arm64)",
                    "cveissue:example-org/one", "suggestion:example-org/one:retry-slack",
                    "ci:example-org/one:构建 测试"):
            with self.subTest(key=key):
                self.assertIsNone(self.refusal(key, public=True))

    def test_key_refusal_refuses_what_breaks_the_key_line(self):
        for key in ("ci:o/r:x --> shown <!-- y", "ci:o/r:a\nb", "ci:o/r:a\rb", "ci:o/r:a\tb",
                    "ci:o/r:a\x00b", "ci:o/r:a\x85b", "ci:o/r:a\u2028b", "ci:o/r:x --y",
                    "ci:o/r:<b>", "ci:o/r:a>b", "ci:o/r:x ", " ci:o/r:x", "ci:o/r:inspector-key"):
            with self.subTest(key=key):
                self.assertIsNotNone(self.refusal(key))

    def test_key_refusal_applies_the_checks_of_every_posted_text(self):
        self.assertIsNone(self.refusal("ci:o/r:secret-word"))  # a private repo
        self.assertIsNotNone(self.refusal("ci:o/r:secret-word", public=True))
        self.assertIsNotNone(self.refusal("ci:o/r:s3cr3t-value"))
        reason = self.refusal("ci:o/r:x ghs_" + "Z9y8X7w6" * 5)
        self.assertIsNotNone(reason)
        self.assertNotIn("Z9y8X7w6", reason)


class OwnerFeedbackTests(unittest.TestCase):
    """The owner's section of an issue body, which no draft may write."""

    def test_owner_feedback_headings(self):
        for line in ("## Owner feedback", "###### owner FEEDBACK", "## Owner feedback  ",
                     "   ## Owner feedback", "## Owner feedback ##", "##\tOwner  feedback:",
                     "### Owner feedback："):
            with self.subTest(line=line):
                self.assertEqual(len(proposal_flow.owner_feedback("Plan.\n%s\n- y\n" % line)), 1)
        for line in ("# Owner feedback", "####### Owner feedback", "##Owner feedback",
                     "    ## Owner feedback", "## Owner feedback notes", "Owner feedback"):
            with self.subTest(line=line):
                self.assertEqual(proposal_flow.owner_feedback("Plan.\n%s\n- y\n" % line), [])

    def test_owner_feedback_section_runs_to_the_next_heading_of_its_level(self):
        body = ("Plan.\n\n## Owner feedback\n- one\n\n### Details\n- two\n\n## Next\n- three\n"
                "\n### Owner feedback\r\n- four\r\n#### Deeper\r\n- five\r\n### Last\r\n- six\n")
        self.assertEqual(proposal_flow.owner_feedback(body), [
            "## Owner feedback\n- one\n\n### Details\n- two",
            "### Owner feedback\n- four\n#### Deeper\n- five"])

    def test_create_body_with_owner_feedback_is_refused(self):
        refusal = proposal_flow.owner_feedback_refusal
        self.assertIsNone(refusal("create", "Plan.\n\nOwner feedback is welcome.\n", None))
        self.assertIsNotNone(refusal("create", "Plan.\n\n## owner feedback\n- go\n", None))

    def test_update_and_rereview_keep_the_issues_owner_feedback(self):
        refusal = proposal_flow.owner_feedback_refusal
        issue = "Old.\n\n## Owner feedback\n- shorter\n\n<!-- inspector-key: k -->\n"
        for kind in ("update", "rereview"):
            with self.subTest(kind=kind):
                # the same section, with other line endings and whitespace around it
                self.assertIsNone(refusal(
                    kind, "New.\r\n\r\n## Owner feedback\r\n- shorter\r\n\r\n", issue))
                for body in ("New.\n",  # dropped
                             "New.\n\n## Owner feedback\n- longer\n",  # changed
                             "New.\n\n## Owner feedback\n- shorter\n\nMore.\n",  # added under it
                             "New.\n\n## Owner feedback\n- shorter\n\n## Owner feedback\n- go\n"):
                    self.assertIsNotNone(refusal(kind, body, issue), body)
                # an issue without the section: the draft adds none
                self.assertIsNone(refusal(kind, "New.\n", "Old.\n"))
                self.assertIsNotNone(refusal(kind, "New.\n\n## Owner feedback\n- go\n", "Old.\n"))


class ReviewCommandTests(unittest.TestCase):
    def test_review_commands_quote_their_paths(self):
        one, two = proposal_flow.review_commands("/work/a dir/panel-0.json")
        self.assertEqual(shlex.split(one), ["python3", "-I", proposal_flow.TEAM_SCRIPT,
                                            "/work/a dir/panel-0.json", "1"])
        self.assertEqual(shlex.split(two)[-1], "2")
        self.assertTrue(os.path.isfile(proposal_flow.TEAM_SCRIPT))


class PurgeTests(unittest.TestCase):
    def test_every_tree_of_a_private_repo_is_deleted_and_public_stays(self):
        with tempfile.TemporaryDirectory() as work:
            dirs = {}
            for name in ("a1", "a2", "pub"):
                dirs[name] = os.path.join(work, name)
                os.makedirs(os.path.join(dirs[name], "src"))
            trees = [("example-org/private", dirs["a1"]), ("example-org/private", dirs["a2"]),
                     ("example-org/public", dirs["pub"])]
            code_dirs = {"example-org/private": dirs["a2"], "example-org/public": dirs["pub"]}
            runner = proposal_flow.ProposalRunner(
                types.SimpleNamespace(), None, None, None, None, work, None, code_dirs, trees)
            runner._purge_private({"example-org/public"}, [])
            self.assertFalse(os.path.exists(dirs["a1"]))
            self.assertFalse(os.path.exists(dirs["a2"]))
            self.assertTrue(os.path.isdir(dirs["pub"]))
            self.assertEqual(code_dirs, {"example-org/public": dirs["pub"]})

    def test_a_private_session_s_files_and_panel_config_are_deleted(self):
        with tempfile.TemporaryDirectory() as work:
            made = [os.path.join(work, "session-0", "draft"), os.path.join(work, "guard-0.json"),
                    os.path.join(work, "panel-0.json"), os.path.join(work, "panel-1.json")]
            os.makedirs(made[0])
            for path in made[1:]:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("{}")
            runner = proposal_flow.ProposalRunner(
                types.SimpleNamespace(), None, None, None, None, work, None, {}, [])
            runner._purge_private({"example-org/public"}, [0])
            self.assertEqual(os.listdir(work), ["panel-1.json"])  # not a private session's


class FetchTests(unittest.TestCase):
    def test_two_runners_in_one_work_dir_fetch_into_different_directories(self):
        class Gh:
            def tarball(self, repo, path):
                with tarfile.open(path, "w") as tf:
                    data = repo.encode()
                    info = tarfile.TarInfo("top/name.txt")
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))

        with tempfile.TemporaryDirectory() as work:
            code_dirs, trees = {}, []
            for repo in ("example-org/one", "example-org/two"):
                runner = proposal_flow.ProposalRunner(
                    types.SimpleNamespace(), None, Gh(), None, None, work, None, code_dirs, trees)
                runner.fetch_sources([repo])
            self.assertEqual([r for r, _ in trees], ["example-org/one", "example-org/two"])
            self.assertEqual(len({d for _, d in trees}), 2)
            for repo, directory in trees:
                self.assertTrue(code_dirs[repo].startswith(directory + os.sep))
                with open(os.path.join(code_dirs[repo], "name.txt"), encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), repo)

    def test_fetch_sources_reports_the_repos_it_could_not_get(self):
        class Gh:
            def tarball(self, repo, path):
                raise proposal_flow.GhError("tarball", "boom")

        with tempfile.TemporaryDirectory() as work:
            runner = proposal_flow.ProposalRunner(
                types.SimpleNamespace(), None, Gh(), None, None, work, None, {}, [])
            self.assertEqual(runner.fetch_sources(["example-org/one"]), ["example-org/one"])


if __name__ == "__main__":
    unittest.main()
