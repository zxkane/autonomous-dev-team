import os
import tempfile
import types
import unittest

from inspector import proposal_flow


class PurgeTests(unittest.TestCase):
    def test_every_tree_of_a_private_repo_is_deleted_and_public_stays(self):
        with tempfile.TemporaryDirectory() as work:
            dirs = {}
            for name in ("a1", "a2", "pub"):
                dirs[name] = os.path.join(work, name)
                os.makedirs(os.path.join(dirs[name], "src"))
            trees = [("example-org/private", dirs["a1"]), ("example-org/private", dirs["a2"]),
                     ("example-org/public", dirs["pub"])]
            code_dirs = {"example-org/private": dirs["a2"], "example-org/public": dirs["pub"]}
            runner = proposal_flow.ProposalRunner(
                types.SimpleNamespace(), None, None, None, None, work, None, code_dirs, trees)
            runner._purge_private({"example-org/public"}, [])
            self.assertFalse(os.path.exists(dirs["a1"]))
            self.assertFalse(os.path.exists(dirs["a2"]))
            self.assertTrue(os.path.isdir(dirs["pub"]))
            self.assertEqual(code_dirs, {"example-org/public": dirs["pub"]})


if __name__ == "__main__":
    unittest.main()
