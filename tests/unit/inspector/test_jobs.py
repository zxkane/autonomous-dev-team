import datetime
import logging
import os
import tempfile
import types
import unittest

from inspector import jobs


class ConfigureLoggingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = logging.getLogger("inspector")
        before = list(root.handlers)
        self.addCleanup(self._drop_new_handlers, root, before)
        old_umask = os.umask(0o022)
        self.addCleanup(os.umask, old_umask)

    @staticmethod
    def _drop_new_handlers(root, before):
        for handler in list(root.handlers):
            if handler not in before:
                root.removeHandler(handler)
                handler.close()

    def test_a_new_state_dir_and_its_logs_are_mode_700(self):
        state_dir = os.path.join(self.tmp.name, "new-state")
        cfg = types.SimpleNamespace(state_dir=state_dir)
        jobs.configure_logging(cfg, False, os.path.join("logs", "x.log"))
        self.assertEqual(os.stat(state_dir).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(os.path.join(state_dir, "logs")).st_mode & 0o777, 0o700)

    def test_an_existing_state_dir_keeps_its_mode(self):
        state_dir = os.path.join(self.tmp.name, "old-state")
        os.mkdir(state_dir)
        os.chmod(state_dir, 0o755)
        cfg = types.SimpleNamespace(state_dir=state_dir)
        jobs.configure_logging(cfg, False, os.path.join("logs", "x.log"))
        self.assertEqual(os.stat(state_dir).st_mode & 0o777, 0o755)

    def test_a_dry_run_creates_nothing(self):
        state_dir = os.path.join(self.tmp.name, "dry-state")
        cfg = types.SimpleNamespace(state_dir=state_dir)
        jobs.configure_logging(cfg, True, os.path.join("logs", "x.log"))
        self.assertFalse(os.path.exists(state_dir))


class WorkDirTests(unittest.TestCase):
    NOW = datetime.datetime(2026, 12, 12, 1, 0, tzinfo=datetime.timezone.utc)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = types.SimpleNamespace(state_dir=os.path.join(tmp.name, "state"))
        self.root = os.path.join(self.cfg.state_dir, "work")

    def test_make_work_dir_is_new_each_time(self):
        first = jobs.make_work_dir(self.cfg, self.NOW)
        self.assertEqual(first, os.path.join(self.root, "20261212T010000Z"))
        with open(os.path.join(first, "left-over"), "w", encoding="utf-8") as fh:
            fh.write("x")
        # a second run that started in the same second
        second = jobs.make_work_dir(self.cfg, self.NOW)
        self.assertEqual(os.path.dirname(second), self.root)
        self.assertTrue(os.path.basename(second).startswith("20261212T010000Z-"), second)
        self.assertEqual(os.listdir(second), [])
        self.assertEqual(os.listdir(first), ["left-over"])
        for path in (first, second):
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o700)

    def test_prune_work_removes_suffixed_dirs(self):
        for name in ("20261201T000000Z", "20261201T000000Z-a1b2c3", "20261211T000000Z",
                     "20261211T000000Z-d4e5f6", "notes", "x-20261201T000000Z",
                     "20261201T000000Zx"):
            os.makedirs(os.path.join(self.root, name))
        jobs.prune_work(self.cfg, self.NOW)
        self.assertEqual(sorted(os.listdir(self.root)),
                         ["20261201T000000Zx", "20261211T000000Z", "20261211T000000Z-d4e5f6",
                          "notes", "x-20261201T000000Z"])


if __name__ == "__main__":
    unittest.main()
