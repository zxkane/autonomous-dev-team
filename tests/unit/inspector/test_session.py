import json
import os
import shlex
import sys
import tempfile
import time
import unittest
from unittest import mock

from inspector import session, slack, weekly
from inspector.config import (Config, Host, ModelCfg, PipelineRepo, SessionApp,
                              Slack, Watchdog)
from inspector.model import Limits
from inspector.runner import Result, Runner, SubprocessRunner
from fakes import FakeRunner

REPO = "example-org/example-repo"
TOKEN = "ghs_" + "A1b2C3d4" * 5


def make_cfg(launcher=None, timeout=3600):
    return Config(
        timezone="UTC", state_dir="/tmp/unused", osv_binary="", slack=Slack(),
        model=ModelCfg(launcher=launcher or ["cc"], model="opus[1m]", cc_project="proj-x"),
        session_app=SessionApp(app_id="123", pem_path="/keys/app.pem",
                               login="example-app[bot]", token_script="/s/gh-app-token.sh"),
        trusted_authors=[], deny_patterns=[], extra_write_dirs=[],
        limits=Limits(session_timeout_seconds=timeout), pipeline_repo=PipelineRepo(),
        projects=[], host=Host(), watchdog=Watchdog())


class OutputRunner(Runner):
    """Writes canned text to stdout_path, like a real session would."""

    def __init__(self, text, rc=0, stderr=""):
        self.text, self.rc, self.stderr, self.calls = text, rc, stderr, []

    def run(self, argv, *, input=None, timeout=None, env=None, cwd=None,
            stdout_path=None):
        self.calls.append({"argv": list(argv), "env": env, "cwd": cwd,
                           "timeout": timeout, "stdout_path": stdout_path})
        if stdout_path:
            with open(stdout_path, "w", encoding="utf-8") as fh:
                fh.write(self.text)
        return Result(self.rc, "", self.stderr)


class TmpDirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = os.path.realpath(self._tmp.name)
        self.work = os.path.join(self.tmp, "work")
        self.code = os.path.join(self.tmp, "code")
        self.guard_dir = os.path.join(self.tmp, "guard")
        for d in (self.work, self.code, self.guard_dir):
            os.mkdir(d)
        self.guard_cfg = os.path.join(self.guard_dir, "guard.json")
        base = {"HOME": self.tmp, "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        patcher = mock.patch.dict(os.environ, base, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_it(self, runner, **kw):
        args = dict(prompt="do it", workdir=self.work, tools=session.PROPOSAL_TOOLS,
                    gh_token=TOKEN, guard_cfg_path=self.guard_cfg, add_dirs=[self.code])
        args.update(kw)
        return session.run_session(runner, make_cfg(), **args)


class MintTokenTests(unittest.TestCase):
    def test_mint_token_argv_and_registration(self):
        r = FakeRunner({("bash",): Result(0, TOKEN + "\n", "")})
        app = make_cfg().session_app
        self.assertEqual(session.mint_token(r, app, REPO), TOKEN)
        call = r.calls[0]
        self.assertEqual(call["argv"], [
            "bash", "-c", 'source "$1" && get_gh_app_token "$2" "$3" "$4" "$5" "$6"', "_",
            "/s/gh-app-token.sh", "123", "/keys/app.pem", "example-org", "example-repo",
            '{"issues":"write","metadata":"read"}'])
        self.assertEqual(call["timeout"], 60)
        self.assertEqual(slack.redact("x " + TOKEN + " y"), "x *** y")

    def test_mint_token_permissions_argument(self):
        r = FakeRunner({("bash",): Result(0, TOKEN + "\n", "")})
        app = make_cfg().session_app
        session.mint_token(r, app, REPO)
        session.mint_token(r, app, REPO, session.SESSION_PERMISSIONS)
        self.assertEqual(r.calls[0]["argv"][-1], session.TOKEN_PERMISSIONS)
        self.assertEqual(r.calls[1]["argv"][-1], '{"issues":"read","metadata":"read"}')
        self.assertEqual(session.SESSION_PERMISSIONS, '{"issues":"read","metadata":"read"}')

    def test_mint_token_failure_has_no_output(self):
        for res in (Result(1, TOKEN, "secret-looking stderr"), Result(0, "  \n", "")):
            r = FakeRunner({("bash",): res})
            with self.assertRaises(session.SessionError) as cm:
                session.mint_token(r, make_cfg().session_app, REPO)
            self.assertEqual(str(cm.exception), "token_mint_failed")


class RunSessionTests(TmpDirCase):
    def test_session_argv_and_env(self):
        os.environ.update({"CC_USAGE": "1", "GITHUB_TOKEN": "stale", "GH_TOKEN": "stale2",
                           "KEEP_ME": "yes"})
        r = FakeRunner({("cc",): Result(0, "", "")})
        out = self.run_it(r)
        self.assertTrue(out.ok)
        self.assertFalse(out.timed_out)
        call = r.calls[0]
        argv, env = call["argv"], call["env"]
        self.assertEqual(argv[:3], ["cc", "-p", "do it"])
        for flag in ("--strict-mcp-config", "--no-session-persistence"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--model") + 1], "opus[1m]")
        self.assertEqual(argv[argv.index("--output-format") + 1], "text")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")
        self.assertEqual(argv[argv.index("--tools") + 1], "Bash,Read,Write,Edit,Glob,Grep,Skill")
        self.assertEqual(argv[argv.index("--add-dir") + 1], self.code)
        self.assertEqual(argv.count("--add-dir"), 1)
        self.assertFalse([a for a in argv if TOKEN in a or "stale" in a])
        self.assertEqual(env["GH_TOKEN"], TOKEN)
        self.assertEqual(env["CC_PROJECT"], "proj-x")
        self.assertEqual(env["CC_USER"], "adt-inspector")
        self.assertFalse(env["CC_USER"].startswith("autonomous-"))
        self.assertNotIn("CC_USAGE", env)
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertEqual(env["KEEP_ME"], "yes")
        self.assertEqual(env["BASH_DEFAULT_TIMEOUT_MS"], "1200000")
        self.assertEqual(env["BASH_MAX_TIMEOUT_MS"], "1200000")
        self.assertEqual(call["cwd"], self.work)
        self.assertEqual(call["timeout"], 3600)
        self.assertEqual(call["stdout_path"], os.path.join(self.work, "session-output.txt"))

    def test_hooks_json_has_one_pre_tool_use_guard(self):
        r = FakeRunner({("cc",): Result(0, "", "")})
        self.run_it(r)
        argv = r.calls[0]["argv"]
        settings = json.loads(argv[argv.index("--settings") + 1])
        entries = settings["hooks"]["PreToolUse"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["matcher"], "Bash|Write|Edit|MultiEdit|NotebookEdit")
        hook = entries[0]["hooks"]
        self.assertEqual(len(hook), 1)
        self.assertEqual(hook[0]["type"], "command")
        words = shlex.split(hook[0]["command"])
        self.assertEqual(words[:2], [sys.executable, "-I"])
        self.assertTrue(os.path.isabs(words[2]))
        self.assertEqual(os.path.basename(words[2]), "guard_hook.py")
        self.assertTrue(os.path.exists(words[2]))
        self.assertEqual(words[3:], [self.guard_cfg])

    def test_session_shell_is_bash(self):
        os.environ.update({"SHELL": "/bin/zsh", "CLAUDE_CODE_SHELL": "/bin/zsh"})
        r = FakeRunner({("cc",): Result(0, "", "")})
        self.run_it(r)
        env = r.calls[0]["env"]
        self.assertEqual(env["CLAUDE_CODE_SHELL"], "/bin/bash")
        self.assertEqual(env["SHELL"], "/bin/bash")

    def test_env_without_gh_token_when_none(self):
        os.environ["GH_TOKEN"] = "parent-token"
        r = FakeRunner({("cc",): Result(0, "", "")})
        self.run_it(r, gh_token=None, tools="Read,Glob,Grep")
        env = r.calls[0]["env"]
        self.assertNotIn("GH_TOKEN", env)
        self.assertIn("--settings", r.calls[0]["argv"])  # still guarded

    def test_tool_lists_are_pinned(self):
        self.assertEqual(session.PROPOSAL_TOOLS, "Bash,Read,Write,Edit,Glob,Grep,Skill")
        self.assertEqual(weekly.REPORT_TOOLS, "Read,Write")

    def test_every_session_needs_a_guard_config(self):
        r = FakeRunner({("cc",): Result(0, "", "")})
        for tools in ("Read", "Read,Glob,Grep,Skill", "Read,Bash", "Read,Write", "Edit",
                      "MultiEdit,Read", "NotebookEdit", session.PROPOSAL_TOOLS,
                      weekly.REPORT_TOOLS):
            with self.subTest(tools=tools):
                with self.assertRaises(ValueError):
                    self.run_it(r, tools=tools, guard_cfg_path=None)
        self.assertEqual(r.calls, [])

    def test_tools_must_be_a_list_of_tool_names(self):
        # `default` gives every built-in tool; a space-separated list is one
        # name to a comma split.
        r = FakeRunner({("cc",): Result(0, "", "")})
        for tools in ("default", "Default", "Read,default", "Bash Read", "Read, Write",
                      " Read", "Read\tWrite", "", "Read,,Write", ",Read", "Read,", None):
            with self.subTest(tools=tools):
                with self.assertRaises(ValueError):
                    self.run_it(r, tools=tools)
        self.assertEqual(r.calls, [])
        self.run_it(r, tools="Read")
        self.assertEqual(r.calls[0]["argv"][r.calls[0]["argv"].index("--tools") + 1], "Read")

    def test_guard_config_must_be_outside_write_directories(self):
        r = FakeRunner({("cc",): Result(0, "", "")})
        inside_work = os.path.join(self.work, "sub", "guard.json")
        with self.assertRaises(ValueError):
            self.run_it(r, guard_cfg_path=inside_work)
        with self.assertRaises(ValueError):
            self.run_it(r, guard_cfg_path=os.path.join(self.code, "guard.json"))
        link = os.path.join(self.tmp, "link")
        os.symlink(self.work, link)
        with self.assertRaises(ValueError):
            self.run_it(r, guard_cfg_path=os.path.join(link, "guard.json"))
        with self.assertRaises(ValueError):
            self.run_it(r, guard_cfg_path=os.path.join(self.work, "..", "work", "g.json"))
        self.assertEqual(r.calls, [])
        # a sibling whose name merely starts like the work directory is outside it
        self.run_it(r, guard_cfg_path=self.work + "-guard.json")
        self.assertEqual(len(r.calls), 1)

    def test_bad_home_refuses_before_starting(self):
        r = FakeRunner({("cc",): Result(0, "", "")})
        for home in ("/", "/dev", "/dev/shm", "/proc", "/proc/self", "relative/dir",
                     "", "/dev/../dev/x", "/tmp/../proc/1"):
            os.environ["HOME"] = home
            with self.assertRaises(session.SessionError) as cm:
                self.run_it(r)
            self.assertEqual(str(cm.exception), "bad_home", home)
        del os.environ["HOME"]
        with self.assertRaises(session.SessionError):
            self.run_it(r)
        self.assertEqual(r.calls, [])
        os.environ["HOME"] = "/home/someone"
        self.run_it(r)
        self.assertEqual(len(r.calls), 1)

    def test_variables_the_guard_refuses_are_removed(self):
        os.environ.update({
            "BASH_ENV": "/x", "ENV": "/y", "PS4": "+", "BASHOPTS": "a", "SHELLOPTS": "b",
            "GIT_SSH_COMMAND": "ssh", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "k",
            "GIT_CONFIG_GLOBAL": "/g", "GIT_PAGER": "less", "PAGER": "less",
            "GIT_EXTERNAL_DIFF": "d", "BASH_FUNC_x%%": "() { :; }", "LANG": "C"})
        r = FakeRunner({("cc",): Result(0, "", "")})
        self.run_it(r)
        env = r.calls[0]["env"]
        for name in ("BASH_ENV", "ENV", "PS4", "BASHOPTS", "SHELLOPTS", "GIT_SSH_COMMAND",
                     "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_GLOBAL", "GIT_PAGER",
                     "PAGER", "GIT_EXTERNAL_DIFF", "BASH_FUNC_x%%"):
            self.assertNotIn(name, env)
        self.assertEqual(env["LANG"], "C")
        self.assertEqual(env["CLAUDE_CODE_SHELL"], "/bin/bash")

    def test_github_host_variables_are_removed(self):
        # P13: gh resolves a repository without a host through GH_HOST and
        # GH_REPO, and the enterprise tokens authenticate on such a host.
        names = ("GH_HOST", "GH_REPO", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
        os.environ.update({"GH_HOST": "github.example.com", "GH_REPO": "example-org/other",
                           "GH_ENTERPRISE_TOKEN": "enterprise-1",
                           "GITHUB_ENTERPRISE_TOKEN": "enterprise-2"})
        r = FakeRunner({("cc",): Result(0, "", "")})
        self.run_it(r)
        env = r.calls[0]["env"]
        for name in names:
            self.assertNotIn(name, env)
        self.assertEqual(env["GH_TOKEN"], TOKEN)

    def test_output_tail_redacts_token(self):
        lines = ["line %d" % i for i in range(100)]
        lines[-1] = "token is " + TOKEN
        r = OutputRunner("\n".join(lines) + "\n")
        slack.register_secret(TOKEN)
        with self.assertLogs("inspector.session", level="INFO") as logs:
            out = self.run_it(r)
        tail = out.output_tail.splitlines()
        self.assertEqual(len(tail), 40)
        self.assertEqual(tail[0], "line 60")
        self.assertEqual(tail[-1], "token is ***")
        self.assertNotIn(TOKEN, out.output_tail)
        self.assertNotIn(TOKEN, "\n".join(logs.output))
        self.assertIn("line 98", "\n".join(logs.output))

    def test_output_tail_falls_back_to_stderr(self):
        r = OutputRunner("", rc=1, stderr="a\nb\nboom " + TOKEN + "\n")
        slack.register_secret(TOKEN)
        with self.assertLogs("inspector.session", level="INFO"):
            out = self.run_it(r)
        self.assertFalse(out.ok)
        self.assertEqual(out.output_tail, "a\nb\nboom ***")

    def test_timeout_result_is_flagged(self):
        r = FakeRunner({("cc",): Result(124, "", "")})
        out = self.run_it(r)
        self.assertTrue(out.timed_out)
        self.assertFalse(out.ok)

    def test_session_timeout_kills_process_group(self):
        pidfile = os.path.join(self.tmp, "child.pid")
        launcher = os.path.join(self.tmp, "launcher.sh")
        with open(launcher, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nsleep 30 &\necho $! > %s\nwait\n" % shlex.quote(pidfile))
        os.chmod(launcher, 0o755)
        cfg = make_cfg(launcher=[launcher], timeout=1)
        started = time.monotonic()
        out = session.run_session(
            SubprocessRunner(kill_grace=2), cfg, prompt="p", workdir=self.work,
            tools="Read", gh_token=None, guard_cfg_path=self.guard_cfg, add_dirs=[])
        self.assertLess(time.monotonic() - started, 20)
        self.assertTrue(out.timed_out)
        self.assertFalse(out.ok)
        with open(pidfile, encoding="utf-8") as fh:
            pid = int(fh.read().strip())
        deadline = time.monotonic() + 5
        alive = True
        while alive and time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
                time.sleep(0.1)
            except ProcessLookupError:
                alive = False
        self.assertFalse(alive, "the session's child is still running")


class RunnerTerminateTests(TmpDirCase):
    def test_terminate_does_not_hang_on_escaped_grandchild(self):
        pidfile = os.path.join(self.tmp, "escaped.pid")
        launcher = os.path.join(self.tmp, "launcher.sh")
        with open(launcher, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n"
                     "setsid sh -c 'echo $$ > %s; exec sleep 30' &\n"
                     "sleep 30\n" % shlex.quote(pidfile))
        os.chmod(launcher, 0o755)
        started = time.monotonic()
        try:
            res = SubprocessRunner(kill_grace=0.5).run([launcher], timeout=1)
            elapsed = time.monotonic() - started
        finally:
            try:
                with open(pidfile, encoding="utf-8") as fh:
                    os.kill(int(fh.read().strip()), 9)
            except (OSError, ValueError):
                pass
        self.assertEqual(res.returncode, 124)
        self.assertLess(elapsed, 10)


if __name__ == "__main__":
    unittest.main()
