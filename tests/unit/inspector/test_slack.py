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
