import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from inspector import cli, config
from inspector.runner import Result, SubprocessRunner

sys.path.insert(0, os.path.dirname(__file__))
from fakes import FakeRunner, with_review_files  # noqa: E402

EXAMPLE = os.path.join(
    os.path.dirname(os.path.abspath(cli.__file__)), "inspector.example.json")


def _example():
    with open(EXAMPLE, encoding="utf-8") as fh:
        return json.load(fh)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _write(self, data, name="c.json"):
        p = os.path.join(self.tmp.name, name)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(data if isinstance(data, str) else json.dumps(data))
        return p

    def _ready(self, data=None):
        """The example config with real review files, as the daily and weekly jobs need."""
        return with_review_files(data if data is not None else _example(), self.tmp.name)

    def test_example_config_loads(self):
        cfg = config.load_config(self._write(self._ready()))
        lim = cfg.limits
        self.assertEqual(lim.new_proposals_per_day, 3)
        self.assertEqual(lim.idle_hours, 6)
        self.assertEqual(lim.tick_fresh_minutes, 15)
        self.assertEqual(lim.proposal_expiry_days, 14)
        self.assertEqual(lim.cve_reraise_days, 30)
        self.assertEqual(lim.root_message_lines, 10)
        self.assertEqual(lim.weekly_suggestions, 3)
        self.assertEqual(lim.weekly_window_days, 7)
        self.assertEqual(lim.session_timeout_seconds, 3600)
        self.assertEqual(lim.lock_wait_seconds, 7200)
        self.assertEqual(lim.retry_limit, 2)
        self.assertEqual(cfg.watchdog.stale_hours, 26)
        self.assertEqual(cfg.watchdog.realert_hours, 72)
        self.assertEqual(cfg.model.cc_project, "pa-inspector")
        self.assertEqual(cfg.model.launcher[0], "bash")
        self.assertTrue(cfg.projects)
        for job in ("daily", "weekly", "watchdog"):
            cfg.require(job)

    def test_an_unknown_or_malformed_time_zone_is_a_config_error(self):
        for name in ("Mars/Base", "America", "../x"):
            with self.subTest(name):
                data = _example()
                data["timezone"] = name
                with self.assertRaisesRegex(config.ConfigError, "timezone"):
                    config.load_config(self._write(data))

    def test_a_known_time_zone_loads(self):
        data = _example()
        data["timezone"] = "Asia/Shanghai"
        self.assertEqual(config.load_config(self._write(data)).timezone, "Asia/Shanghai")

    def test_review_defaults_when_section_missing(self):
        data = _example()
        del data["review"]
        cfg = config.load_config(self._write(data))
        self.assertEqual(cfg.review, config.ReviewCfg())
        self.assertEqual(cfg.review.team, "inspector")
        self.assertEqual(cfg.review.min_responders, 3)
        self.assertEqual(cfg.review.timeout_seconds, 900)
        self.assertEqual(cfg.review.llm_team, "")
        self.assertEqual(cfg.review.team_config, "")

    def test_review_section_validated(self):
        data = _example()
        data["review"]["extra"] = 1
        with self.assertRaises(config.ConfigError) as ctx:
            config.load_config(self._write(data))
        self.assertIn("unknown key(s): extra", str(ctx.exception))
        for key in ("min_responders", "timeout_seconds"):
            data = _example()
            data["review"][key] = 0
            with self.subTest(key=key):
                with self.assertRaises(config.ConfigError) as ctx:
                    config.load_config(self._write(data))
                self.assertIn("review." + key, str(ctx.exception))

    def test_review_llm_team_required_for_daily_and_weekly(self):
        data = _example()
        data["review"]["llm_team"] = ""
        cfg = config.load_config(self._write(data))
        for job in ("daily", "weekly"):
            with self.subTest(job=job):
                with self.assertRaises(config.ConfigError) as ctx:
                    cfg.require(job)
                self.assertIn("review.llm_team", str(ctx.exception))
        cfg.require("watchdog")

    def test_a_whitespace_only_value_counts_as_missing(self):
        data = self._ready()
        data["slack"]["channel"] = " \t"
        cfg = config.load_config(self._write(data))
        for job in config.JOBS:
            with self.subTest(job=job):
                with self.assertRaisesRegex(config.ConfigError, "slack.channel"):
                    cfg.require(job)

    def test_review_paths_must_be_existing_absolute_files_for_daily_and_weekly(self):
        directory = os.path.join(self.tmp.name, "a-directory")
        os.mkdir(directory)
        # "llm_team.sh" exists relative to the working directory, so only the
        # absolute-path check can refuse it
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp.name)
        for field in ("llm_team", "team_config"):
            for name, value in (("whitespace", "  "), ("relative", "llm_team.sh"),
                                ("missing", os.path.join(self.tmp.name, "absent")),
                                ("directory", directory)):
                data = self._ready()
                data["review"][field] = value
                cfg = config.load_config(self._write(data))
                for job in ("daily", "weekly"):
                    with self.subTest(field=field, case=name, job=job):
                        with self.assertRaisesRegex(config.ConfigError, "review." + field):
                            cfg.require(job)
                        out, err = io.StringIO(), io.StringIO()
                        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                            rc = cli.main(["config-check", "--config", self._write(data),
                                           "--job", job])
                        self.assertEqual((rc, out.getvalue()), (2, ""))
                        self.assertIn("review." + field, err.getvalue())
                with self.subTest(field=field, case=name, job="watchdog"):
                    cfg.require("watchdog")

    def test_review_llm_team_path_expanded(self):
        data = _example()
        data["review"]["llm_team"] = "~/x"
        cfg = config.load_config(self._write(data))
        self.assertEqual(cfg.review.llm_team, os.path.expanduser("~/x"))
        self.assertFalse(cfg.review.llm_team.startswith("~"))

    def test_review_team_config_required_for_daily_and_weekly(self):
        data = _example()
        data["review"]["team_config"] = ""
        cfg = config.load_config(self._write(data))
        for job in ("daily", "weekly"):
            with self.subTest(job=job):
                with self.assertRaises(config.ConfigError) as ctx:
                    cfg.require(job)
                self.assertIn("review.team_config", str(ctx.exception))
        cfg.require("watchdog")

    def test_review_team_config_path_expanded(self):
        data = _example()
        data["review"]["team_config"] = "~/t.yaml"
        cfg = config.load_config(self._write(data))
        self.assertEqual(cfg.review.team_config, os.path.expanduser("~/t.yaml"))
        self.assertFalse(cfg.review.team_config.startswith("~"))

    def test_unknown_top_level_key_rejected(self):
        data = _example()
        data["deny_pattern"] = ["typo"]
        data["zzz"] = 1
        with self.assertRaises(config.ConfigError) as ctx:
            config.load_config(self._write(data))
        self.assertIn("unknown top-level key(s): deny_pattern, zzz", str(ctx.exception))

    def test_config_check_exits_2_on_unknown_top_level_key(self):
        fakes = self._fake_handlers()
        data = _example()
        data["deny_pattern"] = ["typo"]
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = cli.main(["config-check", "--config", self._write(data), "--job", "daily"])
        self.assertEqual(rc, 2)
        self.assertIn("deny_pattern", err.getvalue())
        self._assert_no_job_ran(fakes)

    def test_limits_omitted_uses_defaults(self):
        data = _example()
        del data["limits"]
        cfg = config.load_config(self._write(data))
        self.assertEqual(cfg.limits.idle_hours, 6)

    def test_missing_projects_rejected_for_daily_but_ok_for_watchdog(self):
        data = _example()
        data["projects"] = []
        cfg = config.load_config(self._write(data))
        with self.assertRaises(config.ConfigError):
            cfg.require("daily")
        with self.assertRaises(config.ConfigError):
            cfg.require("weekly")
        cfg.require("watchdog")

    def test_unknown_job_rejected(self):
        cfg = config.load_config(EXAMPLE)
        with self.assertRaises(config.ConfigError):
            cfg.require("hourly")

    def test_tilde_paths_expand(self):
        data = _example()
        data["state_dir"] = "~/state-x"
        data["osv_binary"] = "~/bin/osv-scanner"
        data["session_app"]["pem_path"] = "~/app.pem"
        data["projects"][0]["local_dir"] = "~/proj"
        data["projects"][0]["tick_log"] = "~/proj/tick.log"
        data["watchdog"]["last_success_path"] = "/remote/home/last-success"
        data["host"]["state_glob"] = "~/state-x/autonomous-*"
        data["model"]["cc_project"] = "~tag"
        data["model"]["launcher"] = ["bash", "-c", "echo ~", "--"]
        data["extra_write_dirs"] = ["~/extra"]
        data["host"]["disk_paths"] = ["~", "/"]
        cfg = config.load_config(self._write(data))
        home = os.path.expanduser("~")
        self.assertEqual(cfg.state_dir, os.path.join(home, "state-x"))
        self.assertEqual(cfg.osv_binary, os.path.join(home, "bin/osv-scanner"))
        self.assertEqual(cfg.session_app.pem_path, os.path.join(home, "app.pem"))
        self.assertEqual(cfg.projects[0].local_dir, os.path.join(home, "proj"))
        self.assertEqual(cfg.projects[0].tick_log, os.path.join(home, "proj/tick.log"))
        self.assertEqual(cfg.watchdog.last_success_path, "/remote/home/last-success")
        self.assertEqual(cfg.host.state_glob, os.path.join(home, "state-x/autonomous-*"))
        self.assertEqual(cfg.model.cc_project, "~tag")
        self.assertEqual(cfg.model.launcher, ["bash", "-c", "echo ~", "--"])
        self.assertEqual(cfg.extra_write_dirs, [os.path.join(home, "extra")])
        self.assertEqual(cfg.host.disk_paths, [home, "/"])
        for p in (cfg.state_dir, cfg.osv_binary):
            self.assertNotIn("~", p)

    def test_bad_values_rejected(self):
        data = _example()
        data["limits"] = {"idle_hours": "six"}
        with self.assertRaises(config.ConfigError):
            config.load_config(self._write(data))
        data = _example()
        data["limits"] = {"no_such_limit": 1}
        with self.assertRaises(config.ConfigError):
            config.load_config(self._write(data))
        with self.assertRaises(config.ConfigError):
            config.load_config(os.path.join(self.tmp.name, "absent.json"))

    def test_required_project_field_types_checked(self):
        for key, bad in (("public", "false"), ("id", ["x"]), ("id", 5),
                         ("repo", 1), ("tick_log", 1), ("cron_marker", True)):
            data = _example()
            data["projects"][0][key] = bad
            with self.assertRaises(config.ConfigError, msg="%s=%r" % (key, bad)):
                config.load_config(self._write(data))

    def test_duplicate_project_repo_rejected(self):
        data = _example()
        other = dict(data["projects"][0])
        other["id"] = other["id"] + "-two"
        data["projects"].append(other)
        with self.assertRaises(config.ConfigError) as cm:
            config.load_config(self._write(data))
        self.assertIn("duplicate repo", str(cm.exception))

    def test_project_id_must_be_one_safe_path_component(self):
        # P6: the id names the project's directory in the run directory, which
        # the private-source purge deletes; an absolute or `..` id would point
        # outside it.
        for bad in (os.path.join(self.tmp.name, "checkout"), "../x", "a/b", ".", "..", "",
                    "a" * 65, "a b", "-x", "x\n"):
            with self.subTest(id=bad):
                data = _example()
                data["projects"][0]["id"] = bad
                with self.assertRaises(config.ConfigError) as ctx:
                    config.load_config(self._write(data))
                self.assertIn("projects[0].id", str(ctx.exception))
        for good in ("example-project", "example_1.2", "a" * 64, "7"):
            with self.subTest(id=good):
                data = _example()
                data["projects"][0]["id"] = good
                self.assertEqual(config.load_config(self._write(data)).projects[0].id, good)
        data = _example()
        other = dict(data["projects"][0], id="../x", repo="example-org/other")
        data["projects"].append(other)
        with self.assertRaises(config.ConfigError) as ctx:
            config.load_config(self._write(data))
        self.assertEqual(str(ctx.exception),
                         "projects[1].id must be one path component: a letter or digit, "
                         "then up to 63 letters, digits, '.', '_' or '-'")

    def test_duplicate_project_id_rejected(self):
        data = _example()
        data["projects"].append(dict(data["projects"][0]))
        with self.assertRaises(config.ConfigError):
            config.load_config(self._write(data))

    def test_remote_last_success_path_must_be_absolute(self):
        data = _example()
        data["watchdog"]["last_success_path"] = "~/last-success"
        with self.assertRaises(config.ConfigError):
            config.load_config(self._write(data))
        data["watchdog"]["last_success_path"] = "rel/last-success"
        with self.assertRaises(config.ConfigError):
            config.load_config(self._write(data))

    def test_every_job_needs_a_state_dir(self):
        # P25: with an empty state_dir the watchdog kept watchdog.json in the
        # current directory.
        data = _example()
        data["state_dir"] = ""
        cfg = config.load_config(self._write(data))
        for job in config.JOBS:
            with self.subTest(job=job):
                with self.assertRaises(config.ConfigError) as ctx:
                    cfg.require(job)
                self.assertEqual(str(ctx.exception), "%s needs: state_dir" % job)

    def test_the_watchdog_refuses_an_empty_state_dir_before_it_runs(self):
        data = _example()
        data["state_dir"] = ""
        path = self._write(data)
        fakes = self._fake_handlers()
        for argv in (["watchdog", "--config", path],
                     ["config-check", "--config", path, "--job", "watchdog"]):
            with self.subTest(command=argv[0]):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(cli.main(argv), 2)
                self.assertEqual(out.getvalue(), "")  # the installer gets no state dir
                self.assertIn("watchdog needs: state_dir", err.getvalue())
        self._assert_no_job_ran(fakes)

    def test_a_state_dir_that_is_not_absolute_after_expansion_is_refused(self):
        home = os.path.join(self.tmp.name, "home")
        message = "state_dir must be an absolute path after ~ expansion"
        fakes = self._fake_handlers()
        for value, env in (("state", {}), ("./state", {}), ("state/x", {}),
                           ("~/x", {"HOME": "relative-home"}),
                           (None, {"HOME": "relative-home"})):  # the default
            with self.subTest(state_dir=value, env=env):
                data = _example()
                if value is None:
                    del data["state_dir"]
                else:
                    data["state_dir"] = value
                path = self._write(data)
                with mock.patch.dict(os.environ, dict({"HOME": home}, **env)):
                    with self.assertRaises(config.ConfigError) as ctx:
                        config.load_config(path)
                    self.assertEqual(str(ctx.exception), message)
                    for job in config.JOBS:
                        out, err = io.StringIO(), io.StringIO()
                        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                            self.assertEqual(cli.main(
                                ["config-check", "--config", path, "--job", job]), 2)
                            self.assertEqual(cli.main([job, "--config", path]), 2)
                        self.assertEqual(out.getvalue(), "")
                        self.assertEqual(err.getvalue().count(message), 2)
        self._assert_no_job_ran(fakes)

    def test_a_tilde_state_dir_expands_to_an_absolute_path(self):
        home = os.path.join(self.tmp.name, "home")
        data = self._ready()
        data["state_dir"] = "~/x"
        with mock.patch.dict(os.environ, {"HOME": home}):
            cfg = config.load_config(self._write(data))
            del data["state_dir"]
            default = config.load_config(self._write(data, "default.json"))
        self.assertEqual(cfg.state_dir, os.path.join(home, "x"))
        self.assertTrue(os.path.isabs(cfg.state_dir))
        for job in config.JOBS:
            cfg.require(job)
        self.assertEqual(default.state_dir, os.path.join(home, ".local", "state", "pa-inspector"))

    def test_config_check_prints_state_dir(self):
        data = self._ready()
        data["state_dir"] = "~/pa-state"
        good = self._write(data)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["config-check", "--config", good, "--job", "daily"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue().strip(),
                         os.path.expanduser("~/pa-state"))
        bad = self._write("{not json", "bad.json")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["config-check", "--config", bad, "--job", "daily"])
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertTrue(err.getvalue())

    def test_watchdog_requires_a_target_label(self):
        data = self._ready()
        data["watchdog"]["target_label"] = ""
        cfg = config.load_config(self._write(data))
        with self.assertRaisesRegex(config.ConfigError, "watchdog.target_label"):
            cfg.require("watchdog")
        cfg.require("daily")

    def test_watchdog_command_refuses_a_missing_label(self):
        data = _example()
        del data["watchdog"]["target_label"]
        fakes = self._fake_handlers()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["watchdog", "--config", self._write(data)]), 2)
        self.assertIn("watchdog.target_label", err.getvalue())
        self._assert_no_job_ran(fakes)

    def test_stale_hours_must_be_finite_and_positive(self):
        fakes = self._fake_handlers()
        for value in ("inf", "-inf", "nan", "0", "-1", "abc"):
            with self.subTest(value=value):
                err = io.StringIO()
                with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                    cli.main(["watchdog", "--config", EXAMPLE, "--stale-hours=" + value])
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn("--stale-hours", err.getvalue())
                self._assert_no_job_ran(fakes)

    def test_every_job_has_a_handler(self):
        self.assertEqual(set(cli.HANDLERS), set(config.JOBS))
        fakes = self._fake_handlers()
        data = _example()
        data["projects"] = []
        p = self._write(data)
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["weekly", "--config", p]), 2)
        self._assert_no_job_ran(fakes)

    def _fake_handlers(self):
        """Replace every job handler for this test: no test may reach a real
        job (real aws calls, files under the real HOME)."""
        fakes = {job: mock.Mock(return_value=0) for job in config.JOBS}
        patcher = mock.patch.dict(cli.HANDLERS, fakes)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fakes

    def _assert_no_job_ran(self, fakes):
        for job, fake in fakes.items():
            fake.assert_not_called()


class RunnerTests(unittest.TestCase):
    def test_subprocess_runner_captures_output(self):
        r = SubprocessRunner().run(
            ["python3", "-c", "import sys;print(input());sys.stderr.write('e')"],
            input="hello\n")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "hello\n", "e"))

    def test_subprocess_runner_timeout_kills_group(self):
        r = SubprocessRunner(kill_grace=0.2).run(
            ["sh", "-c", "sleep 30 & wait"], timeout=0.3)
        self.assertEqual(r.returncode, 124)

    def test_subprocess_runner_stdout_path_and_env(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "o.txt")
            r = SubprocessRunner().run(
                ["sh", "-c", "printf %s \"$X_INS\""], env={"X_INS": "v",
                "PATH": os.environ["PATH"]}, cwd=d, stdout_path=out)
            self.assertEqual(r.returncode, 0)
            self.assertEqual(r.stdout, "")
            with open(out, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "v")

    def test_subprocess_runner_missing_binary(self):
        r = SubprocessRunner().run(["/nonexistent/binary-x"])
        self.assertEqual(r.returncode, 127)

    def test_fake_runner_prefix_match_and_records(self):
        f = FakeRunner({("gh",): Result(0, "a", ""),
                        ("gh", "api"): Result(0, "b", "")})
        self.assertEqual(f.run(["gh", "api", "x"]).stdout, "b")
        self.assertEqual(f.run(["gh", "pr"]).stdout, "a")
        self.assertEqual(f.run(["zzz"]).returncode, 127)
        self.assertEqual(len(f.calls), 3)


if __name__ == "__main__":
    unittest.main()
