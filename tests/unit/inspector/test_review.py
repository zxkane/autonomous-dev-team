import json
import os
import stat
import tempfile
import threading
import unittest
from unittest import mock

from inspector import github, review
from inspector.runner import Result, Runner


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


class WorkCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.work = os.path.realpath(self._tmp.name)

    def draft(self, title="T", body="B", update=None):
        d = os.path.join(self.work, review.DRAFT_DIR)
        write(os.path.join(d, review.TITLE_FILE), title)
        write(os.path.join(d, review.BODY_FILE), body)
        if update is not None:
            write(os.path.join(d, review.UPDATE_COMMENT_FILE), update)

    def input_json(self):
        write(os.path.join(self.work, "input.json"), json.dumps({
            "findings": [{"kind": "ci", "key": "ci:o/r:CI", "title": "CI is red",
                          "detail": "job test fails", "url": "https://example.com/run/1",
                          "severity": "high", "ids": ["GHSA-1"]}],
            "dependabot_prs": [{"number": 7, "title": "bump x", "url": "https://example.com/pr/7"}],
            "code_dir": "/secret/place/src"}))

    def panel(self, n, sha, answers, missing=(), min_responders=3):
        p = review.Panel(n, sha, min_responders, answers, tuple(missing))
        review.write_panel(os.path.join(review.round_dir(self.work, n), review.PANEL_FILE), p)
        return p

    def result(self, rounds):
        write(os.path.join(self.work, review.REVIEW_DIR, review.RESULT_FILE),
              json.dumps({"rounds": rounds}))


def ans(verdict, *blocking):
    return review.MemberAnswer(verdict, tuple(blocking))


def three(verdict="pass", **extra):
    out = {"a": ans(verdict), "b": ans(verdict), "c": ans(verdict)}
    out.update(extra)
    return out


def finishes(test, fn, fifo, timeout=5.0):
    """fn()'s result, run in a thread. A call still running after `timeout`
    seconds waits on the FIFO `fifo`: the FIFO is opened for writing, so that
    the thread can end, and the test fails."""
    got = []

    def target():
        try:
            got.append((True, fn()))
        except BaseException as exc:  # noqa: BLE001 - raised again in the test's thread
            got.append((False, exc))

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        try:
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass
        worker.join(timeout)
        test.fail("still waiting on the FIFO %s after %s s" % (os.path.basename(fifo), timeout))
    done, value = got[0]
    if not done:
        raise value
    return value


class ParseAnswerTests(unittest.TestCase):
    def test_parse_answer_blockquoted_verdict_line_is_not_the_verdict(self):
        text = 'Someone wrote "VERDICT: fail" above.\n> VERDICT: fail\nBLOCKING: x\n**VERDICT:** pass\n'
        self.assertEqual(review.parse_answer(text).verdict, "pass")

    def test_parse_answer_decorations_and_full_width_colon(self):
        a = review.parse_answer("- **BLOCKING:** step 3 deletes the lockfile\nVERDICT：FAIL\n")
        self.assertEqual(a, review.MemberAnswer("fail", ("step 3 deletes the lockfile",)))

    def test_parse_answer_mid_line_verdict_is_not_a_verdict(self):
        self.assertIsNone(review.parse_answer("The VERDICT: pass would be wrong here.\n"))

    def test_parse_answer_blockquoted_verdict_is_no_answer(self):
        # A quoted VERDICT line, such as a refusal that quotes the requested
        # format, is not the member's verdict; a quoted BLOCKING line still counts.
        for text in ("> VERDICT: pass\n", "I will not review this.\n> **VERDICT:** pass\n",
                     ">VERDICT: fail\n", "  > VERDICT: pass\n"):
            with self.subTest(text=text):
                self.assertIsNone(review.parse_answer(text))
        self.assertEqual(review.parse_answer("> BLOCKING: step 2 is wrong\nVERDICT: fail\n"),
                         review.MemberAnswer("fail", ("step 2 is wrong",)))

    def test_parse_answer_conflicting_verdicts_fail(self):
        a = review.parse_answer("VERDICT: fail\nOn reflection it is fine.\nVERDICT: pass\n")
        self.assertEqual(a.verdict, "fail")
        self.assertEqual(len(a.blocking), 1)
        self.assertTrue(a.blocking[0].startswith("No BLOCKING line; the answer said:"))
        self.assertIn("On reflection it is fine.", a.blocking[0])
        self.assertEqual(review.parse_answer("BLOCKING: x\nVERDICT: fail\n**VERDICT:** PASS\n"),
                         review.MemberAnswer("fail", ("x",)))
        # the same verdict twice is no conflict
        self.assertEqual(review.parse_answer("VERDICT: pass\nVERDICT：PASS\n"),
                         review.MemberAnswer("pass", ()))

    def test_parse_answer_caps_points(self):
        a = review.parse_answer("".join("BLOCKING: %s\n" % ("y" * 600) for _ in range(12)) + "VERDICT: fail\n")
        self.assertEqual(len(a.blocking), 10)
        self.assertTrue(all(len(p) <= 500 for p in a.blocking))

    def test_parse_answer_ignores_none_points(self):
        self.assertEqual(review.parse_answer("BLOCKING: none\nVERDICT: pass\n").blocking, ())


class ParseAnswerFailClosedTests(unittest.TestCase):
    def test_parse_answer_fail_without_points_keeps_the_answer(self):
        a = review.parse_answer("Blocking issues:\n1. Step 2 deletes the lockfile\nVERDICT: fail")
        self.assertEqual(a.verdict, "fail")
        self.assertEqual(len(a.blocking), 1)
        self.assertTrue(a.blocking[0].startswith("No BLOCKING line; the answer said:"))
        self.assertIn("Step 2 deletes the lockfile", a.blocking[0])
        self.assertNotIn("VERDICT", a.blocking[0])
        long = review.parse_answer("z " * 600 + "\nVERDICT: fail\n")
        self.assertLessEqual(len(long.blocking[0]), 500)

    def test_parse_answer_pass_without_points_has_none(self):
        self.assertEqual(review.parse_answer("fine\nVERDICT: pass\n").blocking, ())

    def test_parse_answer_crlf_and_none_punctuation(self):
        self.assertEqual(review.parse_answer("BLOCKING: x\r\nVERDICT: pass\r\n"),
                         review.MemberAnswer("pass", ("x",)))
        for none in ("none.", "None.", "N/A.", "无。", "none!", "NONE"):
            with self.subTest(none):
                self.assertEqual(review.parse_answer("BLOCKING: %s\nVERDICT: pass\n" % none).blocking, ())

    def test_summary_text_shows_the_fail_closed_point(self):
        a = review.parse_answer("1. bad\nVERDICT: fail\n")
        p = review.Panel(1, "s", 1, {"a": a}, ())
        self.assertIn("[a #1] No BLOCKING line; the answer said: 1. bad", review.summary_text(p).split("\n"))


class DraftTests(WorkCase):
    def test_read_draft_rejects_bad_drafts(self):
        def only_body():
            write(os.path.join(self.work, review.DRAFT_DIR, review.BODY_FILE), "B")

        def only_title():
            write(os.path.join(self.work, review.DRAFT_DIR, review.TITLE_FILE), "T")

        cases = {
            "missing title": only_body,
            "missing body": only_title,
            "empty title": lambda: self.draft(" \n", "B"),
            "blank body": lambda: self.draft("T", "  \n "),
            "long title": lambda: self.draft("t" * 257, "B"),
            "two-line title": lambda: self.draft("a\nb", "B"),
            "long body": lambda: self.draft("T", "b" * 60001),
            "empty update": lambda: self.draft("T", "B", update=" \n"),
        }
        for name, setup in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                self.work = os.path.realpath(tmp)
                setup()
                with self.assertRaises(review.DraftError):
                    review.read_draft(self.work)

    def test_read_draft_ok(self):
        self.draft(" T \n", "B\n")
        got = review.read_draft(self.work)
        self.assertEqual((got.title, got.body, got.update_comment), ("T", "B\n", None))
        self.draft("T", "B", update="why")
        self.assertEqual(review.read_draft(self.work).update_comment, "why")

    def test_draft_files_over_their_byte_limit_are_refused(self):
        wide = "\U0001F600"  # four bytes in UTF-8
        self.draft(wide * review.MAX_TITLE, wide * review.MAX_BODY, update=wide * review.MAX_BODY)
        got = review.read_draft(self.work)
        self.assertEqual((len(got.title), len(got.body), len(got.update_comment)),
                         (review.MAX_TITLE, review.MAX_BODY, review.MAX_BODY))
        for name, title, body, update in (
                ("title", "T" + " " * review.TITLE_FILE_MAX, "B", None),
                ("body", "T", "B" + " " * review.BODY_FILE_MAX, None),
                ("update", "T", "B", "U" + " " * review.BODY_FILE_MAX)):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                self.work = os.path.realpath(tmp)
                self.draft(title, body, update=update)
                with self.assertRaises(review.DraftError):
                    review.read_draft(self.work)

    def test_read_draft_refuses_the_eng_review_report(self):
        # C1: plan-eng-review ends its report file with this heading; in the
        # draft it would be filed as the issue body.
        for body in ("Plan.\n\n## GSTACK REVIEW REPORT\n\n| Review | Trigger |\n",
                     "Plan.\n  ## GSTACK REVIEW REPORT  \r\nVERDICT: ENG CLEARED\n"):
            with self.subTest(body=body):
                self.draft("T", body)
                with self.assertRaises(review.DraftError) as caught:
                    review.read_draft(self.work)
                message = str(caught.exception)
                self.assertIn("plan-eng-review's report", message)
                self.assertIn("belongs in its report file, review/eng-review-<round>.md, "
                              "not in the draft", message)
        # only a line that is the heading itself
        self.draft("T", "Plan.\nThe skill writes a ## GSTACK REVIEW REPORT section.\n")
        self.assertEqual(review.read_draft(self.work).title, "T")

    def test_draft_sha256_ignores_title_whitespace(self):
        self.assertEqual(review.draft_sha256(" T \n", "B"), review.draft_sha256("T", "B"))
        self.assertNotEqual(review.draft_sha256("T", "B"), review.draft_sha256("T", "C"))


class PanelFileTests(WorkCase):
    def test_collect_panel_counts_answers_and_missing(self):
        out = os.path.join(self.work, "out")
        write(os.path.join(out, "a.md"), "VERDICT: pass\n")
        write(os.path.join(out, "b.md"), "")
        write(os.path.join(out, "c.md"), "no verdict here\n")
        write(os.path.join(out, "d.err"), "boom")
        write(os.path.join(out, "prompt.md"), "VERDICT: pass\n")
        write(os.path.join(out, ".x.in.md"), "VERDICT: pass\n")
        panel = review.collect_panel(out, round_no=1, sha="s", min_responders=3)
        self.assertEqual(set(panel.answers), {"a"})
        self.assertEqual(panel.missing, ("b", "c", "d"))
        self.assertEqual(panel.responded, 1)
        self.assertFalse(panel.available)

    def test_panel_round_trip_and_bad_json(self):
        p = review.Panel(1, "abc", 3, {"a": ans("fail", "x")}, ("b",))
        path = os.path.join(self.work, "panel.json")
        review.write_panel(path, p)
        self.assertEqual(review.read_panel(path), p)
        write(path, "not json")
        with self.assertRaises(ValueError):
            review.read_panel(path)
        write(path, json.dumps({"round": 1}))
        with self.assertRaises(ValueError):
            review.read_panel(path)

    def test_panel_config_exact_keys_and_mode(self):
        cfg = review.PanelConfig(self.work, "/s/llm_team.sh", "/s/team.yaml", "inspector", 900, 3,
                                 "o/r", "create")
        path = os.path.join(self.work, "cfg.json")
        review.write_panel_config(path, cfg)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(review.load_panel_config(path), cfg)
        with open(path) as fh:
            data = json.load(fh)
        for bad in (dict(data, extra=1), {k: v for k, v in data.items() if k != "repo"},
                    {k: v for k, v in data.items() if k != "team_config"},
                    dict(data, team_config=5), dict(data, timeout_seconds="900")):
            write(path, json.dumps(bad))
            with self.assertRaises(ValueError):
                review.load_panel_config(path)


class WritingRunner(Runner):
    def __init__(self, rc=0, files=None):
        self.rc, self.files, self.calls = rc, files or {}, []

    def run(self, argv, *, input=None, timeout=None, env=None, cwd=None, stdout_path=None):
        self.calls.append({"argv": list(argv), "timeout": timeout, "env": env})
        out = argv[argv.index("--out") + 1]
        for name, text in self.files.items():
            write(os.path.join(out, name), text)
        return Result(self.rc, "out", "err")


class RunPanelTests(WorkCase):
    def cfg(self):
        return review.PanelConfig(self.work, "/s/llm_team.sh", "/s/team.yaml", "inspector", 900, 3,
                                  "o/r", "create")

    def test_run_panel_command_env_and_prompt(self):
        self.draft("My title", "My body")
        self.input_json()
        runner = WritingRunner(files={"a.md": "VERDICT: pass\n"})
        env = {"GH_TOKEN": "t1", "GITHUB_TOKEN": "t2", "PATH": "/usr/bin"}
        with mock.patch.dict(os.environ, env, clear=True):
            panel = review.run_panel(runner, self.cfg(), 1, nonce="NONCE")
        rd = review.round_dir(self.work, 1)
        call = runner.calls[0]
        self.assertEqual(call["argv"], ["bash", "/s/llm_team.sh", "--prompt", rd + "/prompt.md",
                                        "--out", rd + "/panel", "--mode", "inspector",
                                        "--config", "/s/team.yaml"])
        self.assertEqual(call["timeout"], 900)
        self.assertFalse("GH_TOKEN" in call["env"] or "GITHUB_TOKEN" in call["env"],
                         "the panel env must not carry a GitHub token")
        with open(rd + "/prompt.md", encoding="utf-8") as fh:
            lines = fh.read().split("\n")
        text = "\n".join(lines)
        self.assertTrue(lines[0].startswith("你是这次评审的一位独立评审人"))
        self.assertIn("<evidence-NONCE>", text)
        self.assertIn("Title: My title", text)
        self.assertIn("CI is red", text)
        self.assertNotIn("/secret/place", text)
        saved = review.read_panel(rd + "/panel.json")
        self.assertEqual(saved, panel)
        self.assertEqual(saved.draft_sha256, review.draft_sha256("My title", "My body"))
        self.assertEqual(saved.responded, 1)

    def test_run_panel_env_drops_every_github_name(self):
        # S5m: the panel's environment does not depend on its caller's: the
        # two token names and the four of session.GH_HOST_NAMES all go
        self.draft()
        self.input_json()
        runner = WritingRunner(files={"a.md": "VERDICT: pass\n"})
        names = ("GH_TOKEN", "GITHUB_TOKEN", "GH_HOST", "GH_REPO", "GH_ENTERPRISE_TOKEN",
                 "GITHUB_ENTERPRISE_TOKEN")
        env = dict.fromkeys(names, "x")
        env["PATH"] = "/usr/bin"
        with mock.patch.dict(os.environ, env, clear=True):
            review.run_panel(runner, self.cfg(), 1, nonce="n")
        panel_env = runner.calls[0]["env"]
        for name in names:
            with self.subTest(name=name):
                self.assertFalse(name in panel_env, "the panel env must not carry this name")
        self.assertTrue(panel_env.get("PATH") == "/usr/bin", "the panel env keeps PATH")

    def test_run_panel_replaces_old_round(self):
        self.draft()
        self.input_json()
        old = os.path.join(review.round_dir(self.work, 1), "panel", "old.md")
        write(old, "VERDICT: pass\n")
        review.run_panel(WritingRunner(), self.cfg(), 1, nonce="n")
        self.assertFalse(os.path.exists(old))

    def test_run_panel_usage_error_is_unavailable(self):
        self.draft()
        self.input_json()
        panel = review.run_panel(WritingRunner(rc=2, files={"a.md": "VERDICT: pass\n"}),
                                 self.cfg(), 1, nonce="n")
        self.assertEqual(panel.responded, 0)
        self.assertFalse(panel.available)

    def test_run_panel_records_the_exit_status(self):
        for rc, files, status_ in ((2, {"a.md": "VERDICT: pass\n"}, 2), (2, {}, 2), (1, {}, 1),
                                   (0, {"a.md": "VERDICT: pass\n"}, 0)):
            with self.subTest(rc=rc, files=sorted(files)):
                self.draft()
                self.input_json()
                panel = review.run_panel(WritingRunner(rc=rc, files=files), self.cfg(), 1,
                                         nonce="n")
                self.assertEqual(panel.exit_status, status_)
                again = review.read_panel(os.path.join(review.round_dir(self.work, 1),
                                                       review.PANEL_FILE))
                self.assertEqual(again, panel)
        self.assertEqual(panel.responded, 1)
        self.assertEqual(review.run_panel(WritingRunner(rc=2, files={"a.md": "VERDICT: pass\n"}),
                                          self.cfg(), 1, nonce="n").responded, 0)

    def test_a_panel_file_without_an_exit_status_still_reads(self):
        path = os.path.join(review.round_dir(self.work, 1), review.PANEL_FILE)
        review.write_panel(path, review.Panel(1, "s", 3, {"a": ans("pass")}, ("b",)))
        with open(path, encoding="utf-8") as fh:
            self.assertNotIn("exit_status", json.load(fh))
        self.assertIsNone(review.read_panel(path).exit_status)
        for bad in ("2", True, None):
            with self.subTest(bad=bad):
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                data["exit_status"] = bad
                write(path, json.dumps(data))
                with self.assertRaises(ValueError):
                    review.read_panel(path)

    def test_summary_text_names_a_failed_llm_team_when_the_panel_is_unavailable(self):
        none = review.Panel(1, "s", 3, {}, (), 1)
        self.assertEqual(review.summary_text(none).split("\n")[0],
                         "PANEL: unavailable (0 of 0 answered, 3 needed; llm-team exited 1)")
        gone = review.Panel(1, "s", 3, {}, ("a", "b"), 2)
        self.assertEqual(review.summary_text(gone).split("\n")[0],
                         "PANEL: unavailable (0 of 2 answered, 3 needed; llm-team exited 2)")
        short = review.Panel(1, "s", 3, {"a": ans("pass")}, ("b",), 1)
        self.assertEqual(review.summary_text(short).split("\n")[0],
                         "PANEL: unavailable (1 of 2 answered, 3 needed; llm-team exited 1)")
        for panel in (review.Panel(1, "s", 3, {}, (), 0), review.Panel(1, "s", 3, {}, ())):
            with self.subTest(panel=panel):
                line = review.summary_text(panel).split("\n")[0]
                self.assertTrue(line.startswith("PANEL: unavailable ("))
                self.assertNotIn("llm-team exited", line)
        # one member failed, but the quorum answered: the panel stands as it is
        enough = review.Panel(1, "s", 1, {"a": ans("pass")}, ("b",), 1)
        self.assertEqual(review.summary_text(enough).split("\n")[0],
                         "PANEL: available (1 of 2 answered, 1 needed)")

    def test_verify_keeps_the_draft_error_text(self):
        self.draft(title="")
        v = review.verify(self.work, min_responders=3)
        self.assertEqual((v.outcome, v.reason, v.detail), ("invalid", "draft", "the title is empty"))

    def test_summary_text(self):
        p = review.Panel(1, "s", 3, {"a": ans("fail", "bad step"), "b": ans("pass"), "c": ans("pass")}, ("d",))
        lines = review.summary_text(p).split("\n")
        self.assertEqual(lines[0], "PANEL: available (3 of 4 answered, 3 needed)")
        self.assertIn("[a] verdict: fail", lines)
        self.assertIn("[a #1] bad step", lines)
        self.assertIn("[d] no answer", lines)
        q = review.Panel(1, "s", 3, {"a": ans("pass")}, ())
        self.assertTrue(review.summary_text(q).startswith("PANEL: unavailable (1 of 1 answered, 3 needed)"))


class VerifyTests(WorkCase):
    def sha(self):
        return review.draft_sha256("T", "B")

    def eng(self, verdict="pass", points=()):
        return {"verdict": verdict, "points": list(points)}

    def test_verify_pass_after_revision(self):
        self.draft()
        self.panel(1, "old", three("fail", a=ans("fail", "wrong job")))
        self.panel(2, self.sha(), three())
        self.result([
            {"round": 1, "eng": self.eng(), "team": [
                {"member": "a", "index": 1, "confirmed": True, "why": "yes"}]},
            {"round": 2, "eng": self.eng(), "team": []}])
        v = review.verify(self.work, min_responders=3)
        self.assertEqual((v.outcome, v.reason), ("pass", None))
        self.assertEqual(len(v.rounds), 2)
        self.assertFalse(v.rounds[0].team_pass)
        self.assertTrue(v.rounds[1].passed)
        self.assertEqual(v.draft.title, "T")

    def test_verify_pass_in_the_last_round(self):
        # Two revisions: rounds 1 and 2 fail, the last round passes.
        self.draft()
        failing = {"round": 1, "eng": self.eng(), "team": [
            {"member": "a", "index": 1, "confirmed": True, "why": "yes"}]}
        entries = []
        for n in range(1, review.MAX_ROUNDS):
            self.panel(n, "old-%d" % n, three("fail", a=ans("fail", "wrong job")))
            entries.append(dict(failing, round=n))
        self.panel(review.MAX_ROUNDS, self.sha(), three())
        entries.append({"round": review.MAX_ROUNDS, "eng": self.eng(), "team": []})
        self.result(entries)
        v = review.verify(self.work, min_responders=3)
        self.assertEqual((v.outcome, v.reason), ("pass", None))
        self.assertEqual([r.passed for r in v.rounds], [False] * (review.MAX_ROUNDS - 1) + [True])

    def test_verify_unadjudicated_point_counts_as_confirmed(self):
        self.draft()
        self.panel(1, self.sha(), three(a=ans("fail", "p1", "p2")))
        self.result([{"round": 1, "eng": self.eng(), "team": [
            {"member": "a", "index": 1, "confirmed": False, "why": "not true"}]}])
        v = review.verify(self.work, min_responders=3)
        self.assertEqual(v.outcome, "fail")
        self.assertEqual(v.rounds[-1].confirmed_points[0].index, 2)

    def test_verify_point_not_confirmed_passes(self):
        self.draft()
        self.panel(1, self.sha(), three(a=ans("fail", "p1")))
        self.result([{"round": 1, "eng": self.eng(), "team": [
            {"member": "a", "index": 1, "confirmed": False, "why": "code says otherwise"}]}])
        v = review.verify(self.work, min_responders=3)
        self.assertTrue(v.rounds[0].team_pass)
        self.assertEqual(v.outcome, "pass")

    def test_verify_eng_fail_fails(self):
        self.draft()
        self.panel(1, self.sha(), three())
        self.result([{"round": 1, "eng": self.eng("fail", ["bad"]), "team": []}])
        self.assertEqual(review.verify(self.work, min_responders=3).outcome, "fail")

    def test_verify_unavailable_last_round(self):
        self.draft()
        self.panel(1, self.sha(), {"a": ans("pass"), "b": ans("pass")}, missing=("c",))
        self.result([{"round": 1, "eng": self.eng(), "team": []}])
        v = review.verify(self.work, min_responders=3)
        self.assertEqual((v.outcome, v.reason), ("unavailable", "panel"))

    def test_verify_unavailable_first_round_is_invalid(self):
        # The session should have stopped after round 1's unavailable panel;
        # a passing round 2 does not make up for it.
        self.draft()
        self.panel(1, "old", {"a": ans("pass"), "b": ans("pass")}, missing=("c",))
        self.panel(2, self.sha(), three())
        self.result([{"round": 1, "eng": self.eng("fail", ["step 2 is wrong"]), "team": []},
                     {"round": 2, "eng": self.eng(), "team": []}])
        v = review.verify(self.work, min_responders=3)
        self.assertEqual((v.outcome, v.reason), ("invalid", "panel"))

    def test_verify_draft_changed_after_last_round(self):
        self.draft()
        self.panel(1, self.sha(), three())
        self.result([{"round": 1, "eng": self.eng(), "team": []}])
        self.draft("T", "B changed")
        v = review.verify(self.work, min_responders=3)
        self.assertEqual((v.outcome, v.reason), ("invalid", "changed"))

    def test_verify_bad_draft(self):
        v = review.verify(self.work, min_responders=3)
        self.assertEqual((v.outcome, v.reason), ("invalid", "draft"))

    def test_verify_refuses_a_draft_holding_the_eng_review_report(self):
        # Every review file is consistent with the draft, report and all.
        body = "Plan.\n\n## GSTACK REVIEW REPORT\n\nVERDICT: ENG CLEARED\n"
        self.draft("T", body)
        self.panel(1, review.draft_sha256("T", body), three())
        self.result([{"round": 1, "eng": self.eng(), "team": []}])
        v = review.verify(self.work, min_responders=3)
        self.assertEqual((v.outcome, v.reason, v.draft, v.rounds), ("invalid", "draft", None, ()))
        self.assertIn("plan-eng-review's report", v.detail)

    def test_verify_bad_result_files(self):
        self.draft()
        ok = {"round": 1, "eng": self.eng(), "team": []}
        self.panel(1, self.sha(), three())
        rp = os.path.join(self.work, review.REVIEW_DIR, review.RESULT_FILE)
        for name, payload in {
            "no file": None,
            "not json": "{",
            "empty rounds": {"rounds": []},
            "too many rounds": {"rounds": [dict(ok, round=n)
                                           for n in range(1, review.MAX_ROUNDS + 2)]},
            "numbering": {"rounds": [dict(ok, round=2)]},
            "bad eng": {"rounds": [dict(ok, eng={"verdict": "maybe", "points": []})]},
        }.items():
            with self.subTest(name):
                if os.path.exists(rp):
                    os.remove(rp)
                if payload is not None:
                    write(rp, payload if isinstance(payload, str) else json.dumps(payload))
                v = review.verify(self.work, min_responders=3)
                self.assertEqual((v.outcome, v.reason), ("invalid", "result"))
        # a panel on disk for a round the result does not list
        self.panel(2, self.sha(), three())
        self.result([ok])
        v = review.verify(self.work, min_responders=3)
        self.assertEqual((v.outcome, v.reason), ("invalid", "result"))

    def test_verify_fail_without_points_blocks(self):
        self.draft()
        failing = review.parse_answer("1. step 2 is wrong\nVERDICT: fail\n")
        self.panel(1, self.sha(), three(a=failing))
        self.result([{"round": 1, "eng": self.eng(), "team": []}])
        v = review.verify(self.work, min_responders=3)
        self.assertEqual(v.outcome, "fail")
        self.assertEqual(v.rounds[0].confirmed_points[0].index, 1)

    def test_verify_panel_round_mismatch(self):
        self.draft()
        p = review.Panel(2, self.sha(), 3, three(), ())
        review.write_panel(os.path.join(review.round_dir(self.work, 1), review.PANEL_FILE), p)
        self.result([{"round": 1, "eng": self.eng(), "team": []}])
        v = review.verify(self.work, min_responders=3)
        self.assertEqual((v.outcome, v.reason), ("invalid", "panel"))

    def test_verify_missing_panel(self):
        self.draft()
        self.result([{"round": 1, "eng": self.eng(), "team": []}])
        v = review.verify(self.work, min_responders=3)
        self.assertEqual((v.outcome, v.reason), ("invalid", "panel"))


class ReviewFileTests(WorkCase):
    """The review files are read only as regular files of bounded size; any
    other file makes them unusable, at once and without an exception."""

    def passing_review(self):
        self.draft()
        self.panel(1, review.draft_sha256("T", "B"), three())
        self.result([{"round": 1, "eng": {"verdict": "pass", "points": []}, "team": []}])
        self.assertEqual(self.verdict(), ("pass", None))

    def verdict(self):
        v = review.verify(self.work, min_responders=3)
        return v.outcome, v.reason

    def result_path(self):
        return os.path.join(self.work, review.REVIEW_DIR, review.RESULT_FILE)

    def panel_path(self):
        return os.path.join(review.round_dir(self.work, 1), review.PANEL_FILE)

    def test_verify_fifo_body_is_invalid_without_blocking(self):
        self.passing_review()
        body = os.path.join(self.work, review.DRAFT_DIR, review.BODY_FILE)
        os.unlink(body)
        os.mkfifo(body)
        self.assertEqual(finishes(self, self.verdict, body), ("invalid", "draft"))

    def test_verify_symlinked_result_is_invalid(self):
        self.passing_review()
        title = os.path.join(self.work, review.DRAFT_DIR, review.TITLE_FILE)
        for reason, path in (("result", self.result_path()), ("panel", self.panel_path()),
                             ("draft", title)):
            with self.subTest(reason):
                real = path + ".real"
                os.rename(path, real)
                os.symlink(real, path)
                self.assertEqual(self.verdict(), ("invalid", reason))
                os.unlink(path)
                os.rename(real, path)
        self.assertEqual(self.verdict(), ("pass", None))

    def test_oversized_panel_file_is_invalid(self):
        self.passing_review()
        path = self.panel_path()
        with open(path, encoding="utf-8") as fh:
            text = fh.read().rstrip()
        for size, expected in ((review.REVIEW_FILE_MAX, ("pass", None)),
                               (review.REVIEW_FILE_MAX + 1, ("invalid", "panel"))):
            with self.subTest(size=size):
                write(path, text + " " * (size - len(text.encode("utf-8"))))
                self.assertEqual(os.path.getsize(path), size)
                self.assertEqual(self.verdict(), expected)

    def test_deeply_nested_review_files_are_invalid(self):
        self.passing_review()
        nested = "[" * 100000 + "]" * 100000
        for reason, path in (("result", self.result_path()), ("panel", self.panel_path())):
            with self.subTest(reason):
                with open(path, encoding="utf-8") as fh:
                    kept = fh.read()
                write(path, nested)
                self.assertEqual(self.verdict(), ("invalid", reason))
                write(path, kept)

    def test_collect_panel_refuses_unsafe_answer_files(self):
        out = os.path.join(self.work, "out")
        write(os.path.join(out, "a.md"), "VERDICT: pass\n")
        os.mkfifo(os.path.join(out, "b.md"))
        write(os.path.join(self.work, "answer.md"), "VERDICT: pass\n")
        os.symlink(os.path.join(self.work, "answer.md"), os.path.join(out, "c.md"))
        write(os.path.join(out, "d.md"), "x" * review.REVIEW_FILE_MAX + "\nVERDICT: pass\n")
        panel = finishes(self, lambda: review.collect_panel(out, round_no=1, sha="s",
                                                            min_responders=3),
                         os.path.join(out, "b.md"))
        self.assertEqual(set(panel.answers), {"a"})
        self.assertEqual(panel.missing, ("b", "c", "d"))


class TextTests(unittest.TestCase):
    def make_round(self, number=2, eng_pass=True, points=(), answers=None, missing=()):
        panel = review.Panel(number, "s", 3, three() if answers is None else answers, tuple(missing))
        return review.Round(number, eng_pass, (), tuple(points), panel)

    def test_marker_matches_review_re(self):
        rnd = self.make_round()
        self.assertEqual(review.REVIEW_RE.fullmatch(review.marker(rnd)).groups(), ("2", "pass", "pass"))
        self.assertIsNone(review.REVIEW_RE.fullmatch(
            "<!-- inspector-review: round=1 plan-eng-review=pass codex=pass -->"))

    def test_review_re_reads_the_marker_of_every_round_and_no_later_one(self):
        for n in range(1, review.MAX_ROUNDS + 1):
            with self.subTest(round=n):
                m = review.REVIEW_RE.fullmatch(review.marker(self.make_round(n)))
                self.assertEqual(m.groups(), (str(n), "pass", "pass"))
        for n in (0, review.MAX_ROUNDS + 1, 10 + review.MAX_ROUNDS):
            with self.subTest(round=n):
                self.assertIsNone(review.REVIEW_RE.search(review.marker(self.make_round(n))))

    def test_comment_body_lists_points_without_marker(self):
        pts = (review.Point("a", 1, "step 2 is wrong", True, ""),
               review.Point("a", 2, "title vague", False, "title names the job"))
        rnd = self.make_round(1, False, pts, answers=three(a=ans("fail", "step 2 is wrong", "title vague")))
        body = review.comment_body(rnd, 2)
        self.assertIn("Review round 1 of 2", body)
        self.assertIn("[a #1] step 2 is wrong", body)
        self.assertIn("Confirmed.", body)
        self.assertIn("Not confirmed: title names the job", body)
        self.assertNotIn("inspector-review", body)

    def test_comment_body_caps_length(self):
        members = {"m%d" % i: ans("fail", *["x" * 500] * 10) for i in range(6)}
        pts = tuple(review.Point(m, i, "x" * 500, False, "w" * 500)
                    for m in members for i in range(1, 11))
        body = review.comment_body(self.make_round(1, True, pts, answers=members), 2)
        self.assertLessEqual(len(body), 60000)
        self.assertRegex(body.rstrip().split("\n")[-1], r"^\(… \d+ more points not shown\)$")

    def test_comment_body_without_answers(self):
        rnd = self.make_round(1, True, (), answers={}, missing=("a", "b"))
        self.assertIn("Team review: 0 of 2 members answered.", review.comment_body(rnd, 2))

    def test_evidence_text_wrong_types_is_value_error(self):
        for data in ({"findings": "x"}, {"findings": [1]}, {"dependabot_prs": [None]}):
            with self.subTest(str(data)):
                with self.assertRaises(ValueError):
                    review.evidence_text(data)

    def test_strip_key_and_key_line(self):
        k = review.key_line("ci:o/r:CI")
        self.assertEqual(k, "<!-- inspector-key: ci:o/r:CI -->")
        self.assertEqual(github.marker_keys(k), ["ci:o/r:CI"])
        text = "intro\n%s\nmiddle\nend\n%s" % (k, review.key_line("other"))
        out = review.strip_key(text)
        self.assertEqual(github.marker_keys(out), [])
        self.assertIn("middle", out)

    def test_strip_key_keeps_the_text_on_a_markers_line(self):
        # S5i: each marker goes from its line, and the line goes, with its
        # line ending, only when nothing but spaces and tabs is left; other
        # text before or after a marker stays in place
        k = review.key_line("cve:o/r")
        for name, text, expected in (
                ("a heading before the marker", "## Owner feedback %s\nPlease keep it small." % k,
                 "## Owner feedback \nPlease keep it small."),
                ("a heading after the marker", "%s ## Owner feedback\r\nnext" % k,
                 " ## Owner feedback\r\nnext"),
                ("two markers", "a %s b %s c\n" % (k, k), "a  b  c\n"),
                ("a marker alone, as before", "intro\n \t%s\t \nmiddle\n%s" % (k, k),
                 "intro\nmiddle\n")):
            with self.subTest(form=name):
                self.assertEqual(review.strip_key(text), expected)

    def test_evidence_text_leaves_out_code_dir_and_caps(self):
        data = {"findings": [{"kind": "ci", "key": "ci:o/r:CI", "title": "CI is red",
                              "detail": "d", "url": "u", "severity": "high", "ids": ["X"]}],
                "dependabot_prs": [{"number": 7, "title": "bump", "url": "https://example.com/p"}],
                "code_dir": "/secret/place"}
        text = review.evidence_text(data)
        self.assertNotIn("/secret/place", text)
        self.assertIn("#7 bump https://example.com/p", text)
        data["findings"][0]["detail"] = "z" * 30000
        cut = review.evidence_text(data)
        self.assertLessEqual(len(cut), 20000)
        self.assertTrue(cut.endswith("(evidence cut)"))

    def test_evidence_text_gives_the_panel_a_ci_log_excerpt(self):
        finding = {"kind": "ci", "key": "ci:o/r:CI", "title": "CI is red", "detail": "d",
                   "url": "u", "severity": None, "ids": [], "log_file": "/secret/place/ci-log-0.txt",
                   "log_excerpt": "== build\n##[error]boom"}
        text = review.evidence_text({"findings": [finding], "dependabot_prs": []})
        self.assertIn("\nlog excerpt (the failed run's error lines; the drafting session had "
                      "the whole log):\n== build\n##[error]boom", text)
        self.assertNotIn("/secret/place", text)
        finding["log_excerpt"] = 7
        with self.assertRaises(ValueError):
            review.evidence_text({"findings": [finding]})

    def test_panel_prompt_fills_template(self):
        text = review.panel_prompt(repo="o/r", action="update", evidence="EV", title="TT",
                                   body="BB", nonce="N1")
        self.assertIn("<evidence-N1>\nEV\n</evidence-N1>", text)
        self.assertIn("draft update to an existing issue", text)
        self.assertIn("o/r", text)


if __name__ == "__main__":
    unittest.main()
