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


if __name__ == "__main__":
    unittest.main()
