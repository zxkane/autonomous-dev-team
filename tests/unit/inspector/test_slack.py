import json
import logging
import sys
import unittest

from inspector import slack
from inspector.runner import Result

from fakes import FakeRunner

TOKEN = "xoxb-test-123"
ARGV = ["aws", "ssm", "get-parameter", "--name", "/p/token", "--with-decryption",
        "--region", "ap-northeast-1", "--query", "Parameter.Value", "--output", "text"]


class FakePost:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def __call__(self, url, headers, data, timeout):
        self.calls.append((url, headers, data, timeout))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply if isinstance(self.reply, bytes) else json.dumps(self.reply).encode()


class SlackTests(unittest.TestCase):
    def tearDown(self):
        slack._SECRETS.clear()

    def test_post_sends_bearer_and_returns_ts(self):
        fake = FakePost({"ok": True, "ts": "1.2"})
        ts = slack.Slack(TOKEN, fake).post("C1", "hi", thread_ts="0.9")
        self.assertEqual(ts, "1.2")
        url, headers, data, timeout = fake.calls[0]
        self.assertEqual(url, "https://slack.com/api/chat.postMessage")
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(timeout, 30)
        self.assertEqual(json.loads(data.decode()), {
            "channel": "C1", "text": "hi", "unfurl_links": False,
            "unfurl_media": False, "thread_ts": "0.9"})

    def test_post_without_thread_has_no_thread_ts(self):
        fake = FakePost({"ok": True, "ts": "1.2"})
        slack.Slack(TOKEN, fake).post("C1", "hi")
        self.assertNotIn("thread_ts", json.loads(fake.calls[0][2].decode()))

    def test_post_masks_tokens_and_registered_secrets(self):
        # Model-written text (draft titles, review points) reaches Slack.
        slack.register_secret("plain-registered-value")
        fake = FakePost({"ok": True, "ts": "1.2"})
        github_token = "ghp_" + "a1B2c3D4e5" * 4
        slack.Slack(TOKEN, fake).post(
            "C1", "a plain-registered-value b %s c %s d" % (github_token, TOKEN))
        data = fake.calls[0][2].decode()
        for secret in ("plain-registered-value", github_token, TOKEN):
            self.assertNotIn(secret, data)
        self.assertEqual(json.loads(data)["text"], "a *** b *** c *** d")

    def test_post_leaves_plain_text_unchanged(self):
        # None of the masked shapes matches what the messages carry: advisory
        # IDs, commit SHAs, GitHub and Actions links, Chinese text.
        text = ("12-12 巡检\n"
                "• alpha main 上「CI」失败（<https://github.com/example-org/alpha/actions/runs/"
                "20012345678/job/56789012345|运行记录>）\n"
                "• beta 依赖有 2 个高危/严重漏洞（GHSA-1111-2222-3333、CVE-2099-0011）"
                "→ 提案 <https://github.com/example-org/beta/issues/77|#77>（评审通过）\n"
                "「Fix A &amp; B &lt;now&gt;」卡在 team review：commit "
                "0123456789abcdef0123456789abcdef01234567 (c0ffee1) breaks ghost_tests and "
                "gh_pages_build_with_a_very_long_name in ASIA-PACIFIC, xoxo")
        fake = FakePost({"ok": True, "ts": "1.2"})
        slack.Slack(TOKEN, fake).post("C1", text)
        self.assertEqual(json.loads(fake.calls[0][2].decode())["text"], text)

    def test_slack_error_never_contains_token(self):
        fake = FakePost({"ok": False, "error": "channel_not_found"})
        log = logging.getLogger("inspector.test_slack")
        with self.assertLogs(log, level="INFO") as cap:
            try:
                slack.Slack(TOKEN, fake).post("C1", "hi")
            except slack.SlackError as exc:
                text = str(exc)
                log.error("post failed: %s %s", exc, TOKEN)
        self.assertEqual(text, "channel_not_found")
        self.assertNotIn(TOKEN, text)
        handler = logging.Handler()
        handler.addFilter(slack.Redactor())
        rec = log.makeRecord("x", logging.ERROR, "f", 1, "post failed: %s", (TOKEN,), None)
        self.assertTrue(handler.filter(rec))
        self.assertNotIn(TOKEN, rec.getMessage())
        self.assertEqual(len(cap.output), 1)

    def test_error_variants(self):
        with self.assertRaises(slack.SlackError) as c:
            slack.Slack(TOKEN, FakePost({"ok": False})).post("C", "t")
        self.assertEqual(str(c.exception), "unknown_error")
        with self.assertRaises(slack.SlackError) as c:
            slack.Slack(TOKEN, FakePost(b"<html>")).post("C", "t")
        self.assertEqual(str(c.exception), "bad_response")
        with self.assertRaises(slack.SlackError) as c:
            slack.Slack(TOKEN, FakePost(OSError(TOKEN))).post("C", "t")
        self.assertEqual(str(c.exception), "http_error: OSError")
        with self.assertRaises(slack.SlackError) as c:
            slack.Slack(TOKEN, FakePost({"ok": True})).post("C", "t")
        self.assertEqual(str(c.exception), "bad_response")

    def test_read_token_runs_exact_argv_and_registers(self):
        runner = FakeRunner({tuple(ARGV): Result(0, TOKEN + "\n", "")})
        self.assertEqual(slack.read_token(runner, "/p/token", "ap-northeast-1"), TOKEN)
        self.assertEqual(runner.calls[0]["argv"], ARGV)
        self.assertEqual(runner.calls[0]["timeout"], 60)
        self.assertEqual(slack.redact("a " + TOKEN), "a ***")

    def test_read_token_failure_hides_stdout(self):
        for res in (Result(255, "secret-stdout " + TOKEN, "secret-stderr"), Result(0, "\n", "")):
            runner = FakeRunner({tuple(ARGV): res})
            with self.assertRaises(slack.SlackError) as c:
                slack.read_token(runner, "/p/token", "ap-northeast-1")
            self.assertEqual(str(c.exception), "token_read_failed")

    def test_redactor_masks_registered_secrets(self):
        slack.register_secret("")
        slack.register_secret("s3cret-value")
        flt = slack.Redactor()
        log = logging.getLogger("inspector.test_redact")
        try:
            raise ValueError("boom s3cret-value")
        except ValueError:
            exc_info = sys.exc_info()
        rec = log.makeRecord("n", logging.ERROR, "f", 1, "got %s", ("s3cret-value",),
                             exc_info, sinfo="stack s3cret-value")
        self.assertTrue(flt.filter(rec))
        out = logging.Formatter().format(rec)
        self.assertNotIn("s3cret-value", out)
        self.assertIn("got ***", out)
        self.assertIn("boom ***", out)
        self.assertEqual(slack.redact("no secret"), "no secret")
        self.assertEqual(slack.redact("x s3cret-value y s3cret-value"), "x *** y ***")

    def test_slack_registers_token(self):
        slack.Slack(TOKEN, FakePost({}))
        self.assertEqual(slack.redact(TOKEN), "***")


if __name__ == "__main__":
    unittest.main()
