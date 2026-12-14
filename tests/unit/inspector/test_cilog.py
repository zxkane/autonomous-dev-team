import unittest

from inspector import cilog

REPO = "example-org/one"
JOB = "Build / test (arm64)"


def line(text, job=JOB, step="UNKNOWN STEP", stamp="2026-12-13T17:33:07.3574610Z "):
    """One line as `gh run view --log-failed` prints it."""
    return "%s\t%s\t%s%s" % (job, step, stamp, text)


def log(*texts, **kw):
    return "\n".join(line(t, **kw) for t in texts) + "\n"


class RunIdTests(unittest.TestCase):
    def test_run_id_reads_the_run_of_the_same_repo(self):
        for url, expected in (
                ("https://github.com/%s/actions/runs/49081585682" % REPO, 49081585682),
                ("https://github.com/Example-Org/One/actions/runs/7", 7),
                ("https://github.com/%s/actions/runs/7/attempts/2" % REPO, 7),
                ("https://github.com/example-org/other/actions/runs/7", None),
                ("https://github.com/%s/actions/runs/" % REPO, None),
                ("https://github.com/%s/actions/runs/7x" % REPO, None),
                ("https://github.com/%s/issues/7" % REPO, None),
                ("https://example.com/%s/actions/runs/7" % REPO, None),
                ("", None)):
            with self.subTest(url=url):
                self.assertEqual(cilog.run_id(REPO, url), expected)


class CleanTests(unittest.TestCase):
    def test_clean_drops_escape_sequences_and_control_characters(self):
        raw = ("\ufeff" + line("\x1b[31mFAIL\x1b[0m test_x") + "\r\n"
               + line("bell\x07 nul\x00 osc \x1b]0;title\x07end") + "\n")
        text = cilog.clean(raw)
        self.assertEqual(text, line("FAIL test_x") + "\n" + line("bell nul osc end") + "\n")

    def test_clean_drops_colours_that_gh_printed_in_caret_notation(self):
        # gh prints a log's escape bytes as text: ESC [ 0 ; 3 2 m becomes "^[[0;32m".
        raw = log("^[[0;32mPASS^[[0m: ok", "^[[36;1mrun^[[0m ^[[K", "grep '^[a-z]+$' ^[[1A")
        self.assertEqual(cilog.clean(raw), log("PASS: ok", "run ", "grep '^[a-z]+$' ^[[1A"))

    def test_clean_masks_tokens_and_secrets(self):
        token = "ghs_" + "Z9y8X7w6" * 4 + "Z9y8"
        text = cilog.clean(log("token=" + token, "value=hunter2-secret"),
                           secrets=["hunter2-secret"])
        self.assertNotIn(token, text)
        self.assertNotIn("hunter2-secret", text)
        self.assertIn("token=***", text)
        self.assertIn("value=***", text)

    def test_clean_keeps_the_end_of_a_long_log(self):
        raw = "".join("line %06d\n" % i for i in range(cilog.LOG_FILE_MAX // 10))
        raw += "the last line\n"
        text = cilog.clean(raw)
        self.assertLessEqual(len(text), cilog.LOG_FILE_MAX)
        self.assertTrue(text.startswith(cilog.CUT_NOTE))
        self.assertTrue(text.endswith("the last line\n"))


class ExcerptTests(unittest.TestCase):
    def test_excerpt_shows_the_lines_up_to_an_error(self):
        texts = ["step output %d" % i for i in range(200)]
        texts[150] = "##[error]Process completed with exit code 1."
        out = cilog.excerpt(cilog.clean(log(*texts))).split("\n")
        self.assertEqual(out[0], "== " + JOB)
        self.assertEqual(out[1:], texts[150 - cilog.ERROR_CONTEXT:151])

    def test_excerpt_names_the_step_unless_it_is_unknown(self):
        out = cilog.excerpt(log("##[error]boom", step="Run tests"))
        self.assertEqual(out, "== %s / Run tests\n##[error]boom" % JOB)

    def test_excerpt_marks_a_gap_and_a_new_job(self):
        texts = ["a %d" % i for i in range(100)]
        texts[10] = "##[error]first"
        raw = log(*texts) + log("b 0", "##[error]second", job="Lint")
        out = cilog.excerpt(raw).split("\n")
        self.assertIn("##[error]first", out)
        self.assertIn("…", out)
        self.assertEqual(out[-4:], ["…", "== Lint", "b 0", "##[error]second"])
        # an error's context lines come from its own job
        self.assertNotIn("a 50", out)
        self.assertNotIn("a 99", out)

    def test_excerpt_keeps_the_last_errors_within_its_line_budget(self):
        texts = []
        for i in range(30):
            texts += ["context %d-%d" % (i, j) for j in range(10)] + ["##[error]error %d" % i]
        out = cilog.excerpt(log(*texts)).split("\n")
        shown = [x for x in out if x != "…" and not x.startswith("== ")]
        self.assertLessEqual(len(shown), cilog.EXCERPT_LINES)
        self.assertEqual(out[-1], "##[error]error 29")
        self.assertNotIn("##[error]error 0", out)

    def test_excerpt_without_an_error_line_is_the_end_of_the_log(self):
        texts = ["line %d" % i for i in range(500)]
        out = cilog.excerpt(log(*texts)).split("\n")
        self.assertEqual(out[1:], texts[-cilog.EXCERPT_LINES:])

    def test_excerpt_caps_its_size_and_keeps_the_end(self):
        texts = ["x" * 5000 for _ in range(60)] + ["##[error]the end"]
        out = cilog.excerpt(log(*texts))
        self.assertLessEqual(len(out), cilog.EXCERPT_CHARS)
        self.assertTrue(out.endswith("##[error]the end"))
        self.assertTrue(all(len(x) <= cilog.LINE_MAX for x in out.split("\n")))

    def test_excerpt_reads_lines_without_the_gh_prefix(self):
        self.assertEqual(cilog.excerpt("plain line\n##[error]oops\n"), "plain line\n##[error]oops")

    def test_excerpt_of_nothing_is_empty(self):
        self.assertEqual(cilog.excerpt(""), "")
        self.assertEqual(cilog.excerpt("\n\n"), "")


if __name__ == "__main__":
    unittest.main()
