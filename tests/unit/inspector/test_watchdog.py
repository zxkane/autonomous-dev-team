import contextlib
import datetime
import io
import json
import logging
import os
import time
import unittest
from unittest import mock

from inspector import cli, messages, slack, watchdog
from inspector.config import Watchdog
from inspector.runner import Deps, Result, Runner
from world import NOW, SLACK_TOKEN, JobCase

INSTANCE = "i-synthetic1"
REGION = "eu-example-1"
PATH = "/home/example/.local/state/pa-inspector/last-success"
LABEL = "example workstation"
HOUR = 3600


def epoch_ago(hours):
    return int((NOW - datetime.timedelta(hours=hours)).timestamp())


def epoch_ahead(minutes, now=NOW):
    return int((now + datetime.timedelta(minutes=minutes)).timestamp())


def invocation(status="Success", out="", code=0):
    return Result(0, json.dumps({"Status": status, "ResponseCode": code,
                                 "StandardOutputContent": out}), "")


def success(epoch):
    return invocation("Success", "%d\n" % epoch)


MISSING = invocation("Failed", "", 1)


class SsmRunner(Runner):
    """The aws calls the watchdog makes: token read, send-command and polls.

    `polls` is consumed one entry per get-command-invocation. A poll past its
    end sets `overrun` (WatchdogCase.tearDown asserts it stays unset) and
    raises, which the watchdog reports as unreachable."""

    def __init__(self, polls=(), send=None):
        self.polls = list(polls)
        self.overrun = False
        self.send = send or Result(0, "cmd-123\n", "")
        self.token = Result(0, SLACK_TOKEN + "\n", "")
        self.calls = []

    def run(self, argv, *, input=None, timeout=None, env=None, cwd=None,
            stdout_path=None):
        self.calls.append({"argv": list(argv), "timeout": timeout, "env": env})
        head = tuple(argv[:3])
        if head == ("aws", "ssm", "get-parameter"):
            return self.token
        if head == ("aws", "ssm", "send-command"):
            return self.send
        if head == ("aws", "ssm", "get-command-invocation"):
            if not self.polls:
                self.overrun = True
                raise AssertionError("polled past the limit")
            return self.polls.pop(0)
        return Result(127, "", "no fake for %r" % (argv,))

    def of(self, verb):
        return [c for c in self.calls if c["argv"][:3] == ["aws", "ssm", verb]]


class WatchdogCase(JobCase):
    def setUp(self):
        super().setUp()
        self.cfg = self.make_cfg(watchdog=Watchdog(
            target_instance_id=INSTANCE, target_region=REGION, last_success_path=PATH,
            target_label=LABEL, stale_hours=26, realert_hours=72))
        self.sleeps = []
        self.runners = []
        self.addCleanup(self.check_no_overrun)

    def check_no_overrun(self):
        for runner in self.runners:
            self.assertFalse(runner.overrun, "the watchdog polled past the limit")

    def run_watchdog(self, runner, now=NOW, stale_hours=None, dry_run=False):
        self.runners.append(runner)
        deps = Deps(runner, self.http_post, lambda: now, self.sleeps.append)
        return watchdog.run_watchdog(self.cfg, deps, now, stale_hours, dry_run)

    def alert_file(self):
        return self.path("watchdog.json")

    def raw(self):
        with open(self.alert_file(), encoding="utf-8") as fh:
            return fh.read()

    def alert(self):
        with open(self.alert_file(), encoding="utf-8") as fh:
            return json.load(fh)

    def stale_text(self, epoch, hours):
        return messages.watchdog_stale(
            hours, messages.time_label(
                datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc), "UTC"),
            LABEL)

    def future_text(self, epoch):
        return messages.watchdog_future(messages.time_label(
            datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc), "UTC"), LABEL)


class SsmCallTests(WatchdogCase):
    def test_send_and_poll_arguments(self):
        runner = SsmRunner([success(epoch_ago(2))])
        self.assertEqual(self.run_watchdog(runner), 0)
        send = runner.of("send-command")
        self.assertEqual(len(send), 1)
        self.assertEqual(send[0]["timeout"], 60)
        argv = send[0]["argv"]
        self.assertEqual(argv[:8], ["aws", "ssm", "send-command", "--region", REGION,
                                    "--instance-ids", INSTANCE, "--document-name"])
        self.assertEqual(argv[8], "AWS-RunShellScript")
        self.assertEqual(argv[9:], ["--parameters",
                                    json.dumps({"commands": ["stat -c %Y " + PATH]}),
                                    "--query", "Command.CommandId", "--output", "text"])
        poll = runner.of("get-command-invocation")
        self.assertEqual(len(poll), 1)
        self.assertEqual(poll[0]["timeout"], 60)
        self.assertEqual(poll[0]["argv"], [
            "aws", "ssm", "get-command-invocation", "--region", REGION,
            "--command-id", "cmd-123", "--instance-id", INSTANCE, "--output", "json"])
        self.assertEqual(self.sleeps, [5])

    def test_path_is_shell_quoted_in_the_parameters(self):
        self.cfg = self.make_cfg(watchdog=Watchdog(
            target_instance_id=INSTANCE, target_region=REGION,
            last_success_path="/srv/my dir/it's here", target_label=LABEL))
        runner = SsmRunner([success(epoch_ago(2))])
        self.run_watchdog(runner)
        params = json.loads(runner.of("send-command")[0]["argv"][9 + 1])
        self.assertEqual(params["commands"],
                         ["stat -c %Y '/srv/my dir/it'\"'\"'s here'"])

    def test_invocation_not_yet_visible_is_pending(self):
        runner = SsmRunner([
            Result(254, "", "An error occurred (InvocationDoesNotExist) when calling"),
            success(epoch_ago(2))])
        self.assertEqual(self.run_watchdog(runner), 0)
        self.assertEqual(self.posts, [])
        self.assertEqual(self.sleeps, [5, 5])

    def test_pending_statuses_keep_polling(self):
        runner = SsmRunner([invocation("Pending"), invocation("InProgress"),
                            invocation("Delayed"), success(epoch_ago(2))])
        self.assertEqual(self.run_watchdog(runner), 0)
        self.assertEqual(self.posts, [])
        self.assertEqual(len(runner.of("get-command-invocation")), 4)

    def test_pending_until_the_last_poll_is_a_timeout(self):
        runner = SsmRunner([invocation("InProgress")] * 24)
        self.assertEqual(self.run_watchdog(runner), 0)
        self.assertEqual(len(runner.of("get-command-invocation")), 24)
        self.assertEqual(self.sleeps, [5] * 24)
        self.assertEqual(self.posts[0]["text"], messages.watchdog_unreachable("timeout", LABEL))
        self.assertEqual(self.alert()["alerted_for"], "unreachable")

    def test_success_on_the_last_poll_still_counts(self):
        runner = SsmRunner([invocation("InProgress")] * 23 + [success(epoch_ago(2))])
        self.assertEqual(self.run_watchdog(runner), 0)
        self.assertEqual(self.posts, [])

    def test_poll_failure_is_unreachable_with_stderr(self):
        runner = SsmRunner([Result(255, "", "An error occurred (AccessDenied)\nmore")])
        self.assertEqual(self.run_watchdog(runner), 0)
        self.assertEqual(self.posts[0]["text"], messages.watchdog_unreachable(
            "An error occurred (AccessDenied)", LABEL))

    def test_failed_with_code_1_is_missing(self):
        runner = SsmRunner([MISSING])
        self.assertEqual(self.run_watchdog(runner), 0)
        self.assertEqual(self.posts[0]["text"], messages.watchdog_missing(LABEL))

    def test_failed_with_another_code_is_unreachable_with_the_status(self):
        runner = SsmRunner([invocation("Failed", "", 2)])
        self.run_watchdog(runner)
        self.assertEqual(self.posts[0]["text"], messages.watchdog_unreachable("Failed", LABEL))
        self.assertEqual(self.alert()["alerted_for"], "unreachable")

    def test_other_statuses_are_unreachable_with_the_status(self):
        for status in ("TimedOut", "Cancelled"):
            with self.subTest(status=status):
                self.posts.clear()
                self.run_watchdog(SsmRunner([invocation(status)]))
                self.assertEqual(self.posts[0]["text"],
                                 messages.watchdog_unreachable(status, LABEL))
                os.unlink(self.alert_file())

    def test_non_integer_output_is_unreachable(self):
        for out in ("", "not a number\n", "12.5\n", "1 2\n", "-5x", "9" * 400):
            with self.subTest(out=out):
                self.posts.clear()
                self.run_watchdog(SsmRunner([invocation("Success", out)]))
                self.assertEqual(self.posts[0]["text"],
                                 messages.watchdog_unreachable("bad output", LABEL))
                os.unlink(self.alert_file())

    def test_send_failure_is_unreachable(self):
        runner = SsmRunner(send=Result(255, "", "Unable to locate credentials"))
        self.run_watchdog(runner)
        self.assertEqual(self.posts[0]["text"],
                         messages.watchdog_unreachable("Unable to locate credentials", LABEL))
        self.assertEqual(runner.of("get-command-invocation"), [])

    def test_empty_command_id_is_unreachable(self):
        runner = SsmRunner(send=Result(0, "\n", ""))
        self.run_watchdog(runner)
        self.assertEqual(self.alert()["alerted_for"], "unreachable")
        self.assertEqual(runner.of("get-command-invocation"), [])

    def test_runner_exception_is_unreachable_and_redacted(self):
        class Boom(SsmRunner):
            def run(self, argv, **kw):
                if argv[:3] == ["aws", "ssm", "send-command"]:
                    raise RuntimeError("bad %s token" % SLACK_TOKEN)
                return super().run(argv, **kw)

        slack.register_secret(SLACK_TOKEN)
        runner = Boom()
        self.run_watchdog(runner)
        self.assertEqual(self.posts[0]["text"],
                         messages.watchdog_unreachable("bad *** token", LABEL))

    def test_unreachable_text_is_cut_and_redacted(self):
        runner = SsmRunner(send=Result(255, "", "x" * 500))
        self.run_watchdog(runner)
        self.assertEqual(self.posts[0]["text"],
                         messages.watchdog_unreachable("x" * 200, LABEL))
        self.posts.clear()
        os.unlink(self.alert_file())
        slack.register_secret(SLACK_TOKEN)
        self.run_watchdog(SsmRunner(send=Result(255, "", "bad %s here" % SLACK_TOKEN)))
        self.assertEqual(self.posts[0]["text"],
                         messages.watchdog_unreachable("bad *** here", LABEL))

    def test_poll_output_that_is_not_a_json_object_is_a_bad_response(self):
        for out in ("not json", "[1]", "5", ""):
            with self.subTest(out=out):
                self.posts.clear()
                self.run_watchdog(SsmRunner([Result(0, out, "")]))
                self.assertEqual(self.posts[0]["text"],
                                 messages.watchdog_unreachable("bad response", LABEL))
                os.unlink(self.alert_file())


class DecisionTests(WatchdogCase):
    def test_fresh_timestamp_no_alert(self):
        self.assertEqual(self.run_watchdog(SsmRunner([success(epoch_ago(25.9))])), 0)
        self.assertEqual(self.posts, [])
        self.assertFalse(os.path.exists(self.alert_file()))

    def test_exactly_the_limit_is_fresh(self):
        self.run_watchdog(SsmRunner([success(epoch_ago(26))]))
        self.assertEqual(self.posts, [])

    def test_stale_timestamp_alerts_once(self):
        epoch = epoch_ago(26.5)
        self.assertEqual(self.run_watchdog(SsmRunner([success(epoch)])), 0)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0]["channel"], "CEXAMPLE0001")
        self.assertEqual(self.posts[0]["text"], self.stale_text(epoch, 26))
        record = self.alert()
        self.assertEqual(record["alerted_for"], str(epoch))
        self.assertEqual(record["alerted_at"], NOW.isoformat())
        self.assertEqual(oct(os.stat(self.alert_file()).st_mode & 0o777), "0o600")
        later = NOW + datetime.timedelta(hours=1)
        self.assertEqual(self.run_watchdog(SsmRunner([success(epoch)]), now=later), 0)
        self.assertEqual(len(self.posts), 1)
        again = NOW + datetime.timedelta(hours=72)
        self.assertEqual(self.run_watchdog(SsmRunner([success(epoch)]), now=again), 0)
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.alert()["alerted_at"], again.isoformat())
        self.assertIn("98 小时", self.posts[1]["text"])

    def test_just_inside_the_realert_window_stays_quiet(self):
        epoch = epoch_ago(30)
        self.run_watchdog(SsmRunner([success(epoch)]))
        near = NOW + datetime.timedelta(hours=71, minutes=59)
        self.run_watchdog(SsmRunner([success(epoch)]), now=near)
        self.assertEqual(len(self.posts), 1)

    def test_a_different_stale_timestamp_alerts_at_once(self):
        self.run_watchdog(SsmRunner([success(epoch_ago(30))]))
        later = NOW + datetime.timedelta(hours=1)
        newer = int((later - datetime.timedelta(hours=27)).timestamp())
        self.run_watchdog(SsmRunner([success(newer)]), now=later)
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.alert()["alerted_for"], str(newer))

    def test_missing_file_alerts(self):
        self.assertEqual(self.run_watchdog(SsmRunner([MISSING])), 0)
        self.assertEqual(self.posts[0]["text"], messages.watchdog_missing(LABEL))
        self.assertEqual(self.alert()["alerted_for"], "missing")
        self.run_watchdog(SsmRunner([MISSING]), now=NOW + datetime.timedelta(hours=1))
        self.assertEqual(len(self.posts), 1)

    def test_ssm_failure_alerts_unreachable_once(self):
        down = Result(255, "", "Unable to locate credentials")
        self.assertEqual(self.run_watchdog(SsmRunner(send=down)), 0)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.alert()["alerted_for"], "unreachable")
        self.run_watchdog(SsmRunner(send=down), now=NOW + datetime.timedelta(hours=1))
        self.assertEqual(len(self.posts), 1)
        self.run_watchdog(SsmRunner(send=down), now=NOW + datetime.timedelta(hours=73))
        self.assertEqual(len(self.posts), 2)

    def test_a_change_of_situation_alerts_at_once(self):
        self.run_watchdog(SsmRunner([MISSING]))
        self.run_watchdog(SsmRunner(send=Result(255, "", "down")),
                          now=NOW + datetime.timedelta(hours=1))
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.alert()["alerted_for"], "unreachable")

    def test_recovery_clears_state(self):
        self.run_watchdog(SsmRunner([success(epoch_ago(30))]))
        self.assertTrue(os.path.exists(self.alert_file()))
        later = NOW + datetime.timedelta(hours=1)
        self.run_watchdog(SsmRunner([success(int(later.timestamp()) - 60)]), now=later)
        self.assertFalse(os.path.exists(self.alert_file()))
        self.assertEqual(len(self.posts), 1)
        # a new failure straight after the recovery alerts again
        stale = NOW + datetime.timedelta(hours=40)
        self.run_watchdog(SsmRunner([success(epoch_ago(30))]), now=stale)
        self.assertEqual(len(self.posts), 2)

    def test_a_last_success_over_ten_minutes_ahead_alerts_and_is_no_recovery(self):
        # P17: the inspector host's clock is ahead. Read as fresh, this time
        # would clear the earlier alert and hide the outage.
        self.run_watchdog(SsmRunner([success(epoch_ago(30))]))  # an earlier stale alert
        later = NOW + datetime.timedelta(hours=1)
        ahead = epoch_ahead(11, now=later)
        with self.assertLogs("inspector.watchdog", "INFO") as logged:
            self.assertEqual(self.run_watchdog(SsmRunner([success(ahead)]), now=later), 0)
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.posts[1]["text"], self.future_text(ahead))
        self.assertEqual(self.alert(), {"alerted_for": "future:%d" % ahead,
                                        "alerted_at": later.isoformat()})
        self.assertNotIn("fresh", "\n".join(logged.output))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_watchdog(SsmRunner([success(ahead)]), now=later, dry_run=True)
        self.assertIn("watchdog: future", out.getvalue())
        self.assertNotIn("fresh", out.getvalue())

    def test_a_future_time_follows_the_realert_rules(self):
        ahead = epoch_ahead(100 * 60)  # still ahead three days later
        self.run_watchdog(SsmRunner([success(ahead)]))
        self.assertEqual(self.posts[0]["text"], self.future_text(ahead))
        hour = NOW + datetime.timedelta(hours=1)
        self.assertEqual(self.run_watchdog(SsmRunner([success(ahead)]), now=hour), 0)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.alert(), {"alerted_for": "future:%d" % ahead,
                                        "alerted_at": NOW.isoformat()})
        again = NOW + datetime.timedelta(hours=72)
        self.run_watchdog(SsmRunner([success(ahead)]), now=again)
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.alert()["alerted_at"], again.isoformat())
        # a different future time is a new situation, alerted at once
        self.run_watchdog(SsmRunner([success(ahead + 60)]), now=again)
        self.assertEqual(len(self.posts), 3)

    def test_a_future_time_past_the_last_date_is_shown_as_the_number(self):
        far = 999999999999999  # 15 digits: _read_epoch accepts it, no datetime holds it
        self.assertEqual(self.run_watchdog(SsmRunner([success(far)])), 0)
        self.assertEqual(self.posts[0]["text"], messages.watchdog_future(str(far), LABEL))
        self.assertEqual(self.alert()["alerted_for"], "future:%d" % far)

    def test_up_to_ten_minutes_ahead_is_fresh(self):
        for minutes in (5, 10):
            with self.subTest(minutes=minutes):
                self.run_watchdog(SsmRunner([MISSING]))  # an alert to clear
                self.assertTrue(os.path.exists(self.alert_file()))
                self.assertEqual(self.run_watchdog(SsmRunner([success(epoch_ahead(minutes))])), 0)
                self.assertFalse(os.path.exists(self.alert_file()))
        self.assertEqual(len(self.posts), 2)  # the two missing alerts only

    def test_stale_hours_override(self):
        epoch = epoch_ago(5)
        self.run_watchdog(SsmRunner([success(epoch)]))
        self.assertEqual(self.posts, [])
        self.run_watchdog(SsmRunner([success(epoch)]), stale_hours=4)
        self.assertEqual(len(self.posts), 1)
        self.assertIn("5 小时", self.posts[0]["text"])
        old = epoch_ago(27)
        self.posts.clear()
        os.unlink(self.alert_file())
        self.run_watchdog(SsmRunner([success(old)]), stale_hours=48)
        self.assertEqual(self.posts, [])

    def test_unreadable_or_malformed_state_counts_as_no_file(self):
        os.makedirs(self.state_dir)
        stamp = NOW.isoformat()
        for content in ("{not json", "[]", '{"alerted_for": 5}',
                        '{"alerted_for": "missing", "alerted_at": "yesterday"}',
                        '{"alerted_for": 5, "alerted_at": "%s"}' % stamp,
                        '{"alerted_for": "missing", "alerted_at": "2026-12-12T00:30:00"}'):
            with self.subTest(content=content):
                self.posts.clear()
                with open(self.alert_file(), "w", encoding="utf-8") as fh:
                    fh.write(content)
                self.assertEqual(self.run_watchdog(SsmRunner([MISSING])), 0)
                self.assertEqual(len(self.posts), 1)
                self.assertEqual(self.alert()["alerted_for"], "missing")

    def test_fresh_run_without_a_state_file_is_fine(self):
        self.assertEqual(self.run_watchdog(SsmRunner([success(epoch_ago(1))])), 0)
        self.assertEqual(self.run_watchdog(SsmRunner([success(epoch_ago(1))])), 0)


class FailureTests(WatchdogCase):
    def test_post_failure_exits_1_and_keeps_the_file_unchanged(self):
        old = {"alerted_for": "missing", "alerted_at": (NOW - datetime.timedelta(
            hours=100)).isoformat()}
        os.makedirs(self.state_dir)
        with open(self.alert_file(), "w", encoding="utf-8") as fh:
            json.dump(old, fh)
        before = self.raw()
        self.post_fails = True
        self.assertEqual(self.run_watchdog(SsmRunner([MISSING])), 1)
        self.assertEqual(self.raw(), before)
        self.post_fails = False
        self.assertEqual(self.run_watchdog(SsmRunner([MISSING])), 0)
        self.assertEqual(len(self.posts), 1)

    def test_an_alert_that_cannot_be_recorded_is_logged_and_exits_1(self):
        with mock.patch.object(watchdog.jobs, "write_json",
                               side_effect=OSError("disk full")), \
                self.assertLogs("inspector.watchdog", "ERROR") as logged:
            self.assertEqual(self.run_watchdog(SsmRunner([MISSING])), 1)
        self.assertEqual(len(self.posts), 1)
        line = "\n".join(logged.output)
        self.assertIn("posted; cannot record it", line)
        self.assertIn("disk full", line)
        self.assertIn("missing", line)

    def test_a_failed_delete_on_recovery_is_logged_and_exits_1(self):
        self.run_watchdog(SsmRunner([MISSING]))
        with mock.patch.object(watchdog.os, "unlink",
                               side_effect=PermissionError("denied")), \
                self.assertLogs("inspector.watchdog", "ERROR") as logged:
            rc = self.run_watchdog(SsmRunner([success(epoch_ago(1))]))
        self.assertEqual(rc, 1)
        self.assertIn("cannot clear the alert state", "\n".join(logged.output))
        self.assertIn("denied", "\n".join(logged.output))
        self.assertTrue(os.path.exists(self.alert_file()))

    def test_post_failure_without_a_file_leaves_none(self):
        self.post_fails = True
        self.assertEqual(self.run_watchdog(SsmRunner([MISSING])), 1)
        self.assertFalse(os.path.exists(self.alert_file()))

    def test_token_failure_exits_1_and_posts_nothing(self):
        runner = SsmRunner([MISSING])
        runner.token = Result(255, "", "denied")
        self.assertEqual(self.run_watchdog(runner), 1)
        self.assertEqual(self.posts, [])
        self.assertFalse(os.path.exists(self.alert_file()))

    def test_fresh_run_does_not_need_the_token(self):
        runner = SsmRunner([success(epoch_ago(1))])
        runner.token = Result(255, "", "denied")
        self.assertEqual(self.run_watchdog(runner), 0)

    def test_deduplicated_run_does_not_need_the_token(self):
        epoch = epoch_ago(30)
        self.run_watchdog(SsmRunner([success(epoch)]))
        runner = SsmRunner([success(epoch)])
        runner.token = Result(255, "", "denied")
        self.assertEqual(self.run_watchdog(runner, now=NOW + datetime.timedelta(hours=1)), 0)
        self.assertEqual(runner.of("get-parameter"), [])

    def test_the_token_never_reaches_argv_or_the_post_text(self):
        runner = SsmRunner([MISSING])
        self.run_watchdog(runner)
        for call in runner.calls:
            self.assertNotIn(SLACK_TOKEN, " ".join(call["argv"]))
        self.assertNotIn(SLACK_TOKEN, self.posts[0]["text"])


class DryRunTests(WatchdogCase):
    def dry(self, runner, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.run_watchdog(runner, dry_run=True, **kw)
        return rc, out.getvalue()

    def test_dry_run_alert_posts_and_writes_nothing(self):
        runner = SsmRunner([MISSING])
        rc, out = self.dry(runner)
        self.assertEqual(rc, 0)
        self.assertEqual(self.posts, [])
        self.assertEqual(runner.of("get-parameter"), [])
        self.assertFalse(os.path.exists(self.state_dir))
        self.assertIn(messages.watchdog_missing(LABEL), out)
        self.assertIn("missing", out)

    def test_dry_run_keeps_an_existing_file_on_alert_and_on_recovery(self):
        self.run_watchdog(SsmRunner([MISSING]))
        before = self.raw()
        rc, out = self.dry(SsmRunner([MISSING]), now=NOW + datetime.timedelta(hours=100))
        self.assertEqual(rc, 0)
        self.assertEqual(self.raw(), before)
        self.assertEqual(len(self.posts), 1)
        rc, out = self.dry(SsmRunner([success(epoch_ago(1))]))
        self.assertEqual(self.raw(), before)
        self.assertIn("fresh", out)

    def test_dry_run_reports_a_deduplicated_alert(self):
        self.run_watchdog(SsmRunner([MISSING]))
        rc, out = self.dry(SsmRunner([MISSING]), now=NOW + datetime.timedelta(hours=1))
        self.assertEqual(rc, 0)
        self.assertIn("already alerted", out)
        self.assertNotIn(messages.watchdog_missing(LABEL), out)


class LoggingAndCliTests(WatchdogCase):
    def handlers(self):
        root = logging.getLogger("inspector")
        before = list(root.handlers)
        self.addCleanup(lambda: [root.removeHandler(h) or h.close()
                                 for h in list(root.handlers) if h not in before])
        return root, before

    def test_log_handlers_redact(self):
        root, before = self.handlers()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            watchdog.configure_logging(self.cfg, dry_run=False)
        added = [h for h in root.handlers if h not in before]
        self.assertEqual(len(added), 2)
        for handler in added:
            self.assertTrue(any(isinstance(f, slack.Redactor) for f in handler.filters))
        slack.register_secret(SLACK_TOKEN)
        logging.getLogger("inspector.watchdog").warning("leak %s", SLACK_TOKEN)
        self.assertNotIn(SLACK_TOKEN, err.getvalue())
        with open(os.path.join(self.state_dir, "logs", "watchdog.log"), encoding="utf-8") as fh:
            content = fh.read()
        self.assertIn("leak ***", content)
        self.assertNotIn(SLACK_TOKEN, content)

    def test_dry_run_logging_creates_no_files(self):
        self.handlers()
        watchdog.configure_logging(self.cfg, dry_run=True)
        self.assertFalse(os.path.exists(self.state_dir))

    def test_a_failed_post_is_logged_without_the_token(self):
        root, before = self.handlers()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            watchdog.configure_logging(self.cfg, dry_run=True)
        boom = RuntimeError("down, token %s" % SLACK_TOKEN)
        with mock.patch.object(slack.Slack, "post", side_effect=boom):
            self.assertEqual(self.run_watchdog(SsmRunner([MISSING])), 1)
        self.assertIn("watchdog alert (missing) failed: down, token ***", err.getvalue())
        self.assertNotIn(SLACK_TOKEN, err.getvalue())

    def test_cli_watchdog_passes_the_options(self):
        path = os.path.join(self.tmp, "cfg.json")
        with open(os.path.join(os.path.dirname(os.path.abspath(cli.__file__)),
                               "inspector.example.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        with mock.patch.object(watchdog, "configure_logging") as logs, \
                mock.patch.object(watchdog, "run_watchdog", return_value=0) as run:
            rc = cli.main(["watchdog", "--config", path, "--stale-hours", "3.5", "--dry-run"])
        self.assertEqual(rc, 0)
        logs.assert_called_once()
        self.assertTrue(logs.call_args.args[1])
        self.assertIsInstance(run.call_args.args[1], Deps)
        self.assertIs(run.call_args.args[1].sleep, time.sleep)
        self.assertIsNotNone(run.call_args.args[2].tzinfo)
        self.assertEqual(run.call_args.args[3], 3.5)
        self.assertTrue(run.call_args.args[4])
        with mock.patch.object(watchdog, "configure_logging") as logs, \
                mock.patch.object(watchdog, "run_watchdog", return_value=0) as run:
            cli.main(["watchdog", "--config", path])
        self.assertFalse(logs.call_args.args[1])
        self.assertIsNone(run.call_args.args[3])
        self.assertFalse(run.call_args.args[4])


if __name__ == "__main__":
    unittest.main()
