import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

import inspector
from inspector import review, team_review
from inspector.runner import Result, Runner


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


class PanelWriter(Runner):
    def __init__(self, answers):
        self.answers = answers

    def run(self, argv, *, input=None, timeout=None, env=None, cwd=None, stdout_path=None):
        out = argv[argv.index("--out") + 1]
        for name, text in self.answers.items():
            write(os.path.join(out, name), text)
        return Result(0, "", "")


class TeamReviewTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.work = os.path.join(os.path.realpath(self._tmp.name), "work")
        os.mkdir(self.work)
        self.cfg_path = os.path.join(self.work, "panel-config.json")
        review.write_panel_config(self.cfg_path, review.PanelConfig(
            self.work, "/s/llm_team.sh", "/s/team.yaml", "inspector", 900, 3, "o/r", "create"))

    def call(self, argv, runner=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = team_review.main(argv, runner)
        return rc, out.getvalue(), err.getvalue()

    def test_usage_errors_exit_2(self):
        self.assertEqual(self.call([])[0], 2)
        self.assertEqual(self.call([self.cfg_path, "0"])[0], 2)
        self.assertEqual(self.call([self.cfg_path, str(review.MAX_ROUNDS + 1)])[0], 2)
        self.assertEqual(self.call([os.path.join(self.work, "nope.json"), "1"])[0], 2)

    def test_the_review_has_three_rounds(self):
        self.assertEqual(review.MAX_ROUNDS, 3)

    def test_every_round_up_to_the_last_runs(self):
        d = os.path.join(self.work, review.DRAFT_DIR)
        write(os.path.join(d, review.TITLE_FILE), "T")
        write(os.path.join(d, review.BODY_FILE), "B")
        write(os.path.join(self.work, "input.json"), json.dumps({"findings": [], "dependabot_prs": []}))
        runner = PanelWriter({name: "VERDICT: pass\n" for name in ("a.md", "b.md", "c.md")})
        for n in range(1, review.MAX_ROUNDS + 1):
            with self.subTest(round=n):
                rc, out, _ = self.call([self.cfg_path, str(n)], runner)
                self.assertEqual(rc, 0)
                self.assertTrue(out.startswith("PANEL: available"))
                panel = review.read_panel(os.path.join(review.round_dir(self.work, n),
                                                       review.PANEL_FILE))
                self.assertEqual(panel.round, n)

    def test_main_prints_summary(self):
        d = os.path.join(self.work, review.DRAFT_DIR)
        write(os.path.join(d, review.TITLE_FILE), "T")
        write(os.path.join(d, review.BODY_FILE), "B")
        write(os.path.join(self.work, "input.json"), json.dumps({"findings": [], "dependabot_prs": []}))
        runner = PanelWriter({"a.md": "BLOCKING: step 1 is wrong\nVERDICT: fail\n",
                              "b.md": "VERDICT: pass\n", "c.md": "VERDICT: pass\n",
                              "d.md": "garbled\n"})
        rc, out, _ = self.call([self.cfg_path, "1"], runner)
        self.assertEqual(rc, 0)
        self.assertEqual(out.split("\n")[0], "PANEL: available (3 of 4 answered, 3 needed)")
        self.assertIn("[a #1] step 1 is wrong", out)
        self.assertIn("[d] no answer", out)

    def test_main_draft_error_exits_2(self):
        write(os.path.join(self.work, "input.json"), "{}")
        rc, out, err = self.call([self.cfg_path, "1"], PanelWriter({}))
        self.assertEqual(rc, 2)
        self.assertIn("draft", out + err)

    def test_main_bad_input_json_types_exit_2(self):
        d = os.path.join(self.work, review.DRAFT_DIR)
        write(os.path.join(d, review.TITLE_FILE), "T")
        write(os.path.join(d, review.BODY_FILE), "B")
        write(os.path.join(self.work, "input.json"), json.dumps({"findings": "nope"}))
        rc, out, err = self.call([self.cfg_path, "1"], PanelWriter({}))
        self.assertEqual(rc, 2)
        self.assertIn("panel:", out + err)

    def test_entry_point_runs_isolated(self):
        script = os.path.join(os.path.dirname(inspector.__file__), "team_review.py")
        proc = subprocess.run([sys.executable, "-I", script], capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
