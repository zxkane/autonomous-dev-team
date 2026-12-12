import io
import os
import tarfile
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


class FetchTests(unittest.TestCase):
    def test_two_runners_in_one_work_dir_fetch_into_different_directories(self):
        class Gh:
            def tarball(self, repo, path):
                with tarfile.open(path, "w") as tf:
                    data = repo.encode()
                    info = tarfile.TarInfo("top/name.txt")
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))

        with tempfile.TemporaryDirectory() as work:
            code_dirs, trees = {}, []
            for repo in ("example-org/one", "example-org/two"):
                runner = proposal_flow.ProposalRunner(
                    types.SimpleNamespace(), None, Gh(), None, None, work, None, code_dirs, trees)
                runner.fetch_sources([repo])
            self.assertEqual([r for r, _ in trees], ["example-org/one", "example-org/two"])
            self.assertEqual(len({d for _, d in trees}), 2)
            for repo, directory in trees:
                self.assertTrue(code_dirs[repo].startswith(directory + os.sep))
                with open(os.path.join(code_dirs[repo], "name.txt"), encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), repo)

    def test_fetch_sources_reports_the_repos_it_could_not_get(self):
        class Gh:
            def tarball(self, repo, path):
                raise proposal_flow.GhError("tarball", "boom")

        with tempfile.TemporaryDirectory() as work:
            runner = proposal_flow.ProposalRunner(
                types.SimpleNamespace(), None, Gh(), None, None, work, None, {}, [])
            self.assertEqual(runner.fetch_sources(["example-org/one"]), ["example-org/one"])


if __name__ == "__main__":
    unittest.main()
