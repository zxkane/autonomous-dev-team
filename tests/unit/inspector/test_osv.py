import dataclasses
import io
import json
import os
import tarfile
import tempfile
import types
import unittest
from unittest import mock

from inspector import model, osv
from inspector.runner import Result
from fakes import FakeRunner

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = "/opt/bin/osv-scanner"
SRC = "/work/src"
SCAN = (BIN, "scan", "source")


def _fixture():
    with open(os.path.join(HERE, "fixtures", "osv.json"), encoding="utf-8") as fh:
        return json.load(fh)


def _project():
    return model.Project(id="demo", repo="example-org/example-repo", public=True,
                         local_dir="/x", tick_log="/x/log", cron_marker="m")


def _adv(ids, package="pkg", version="1.0.0", severity="high", score=8.0,
         fixed=(), path="package-lock.json"):
    return osv.Advisory(ids=frozenset(ids), package=package, version=version,
                        ecosystem="npm", severity=severity, score=score,
                        fixed=list(fixed), source_path=path)


# The advisory texts in fixtures/osv.json. They are written by strangers (a
# dependency's maintainer can publish one), so no finding carries them (F5).
SUMMARIES = ("Prototype pollution in example-lib", "A different advisory on the same package",
             "Denial of service in other-lib")


class ScanTests(unittest.TestCase):
    def _scan(self, result):
        runner = FakeRunner({SCAN: result})
        return runner, osv.scan(runner, BIN, SRC)

    def test_runs_the_documented_command_with_a_timeout(self):
        runner, _ = self._scan(Result(0, '{"results": []}', ""))
        self.assertEqual(runner.calls[0]["argv"],
                         [BIN, "scan", "source", "-r", "--format", "json", SRC])
        self.assertEqual(runner.calls[0]["timeout"], osv.SCAN_TIMEOUT)
        self.assertEqual(osv.SCAN_TIMEOUT, 600)

    def test_exit_1_means_vulnerabilities_found(self):
        _, report = self._scan(Result(1, json.dumps(_fixture()), ""))
        self.assertEqual(len(report["results"]), 1)

    def test_exit_128_means_no_packages(self):
        _, report = self._scan(Result(128, "", "no packages found"))
        self.assertEqual(report, {"results": []})

    def test_exit_127_raises(self):
        with self.assertRaises(osv.OsvError):
            self._scan(Result(127, "", "cannot run osv-scanner"))

    def test_timeout_and_other_codes_raise_without_leaking_output(self):
        for rc in (124, 2, 130):
            with self.assertRaises(osv.OsvError) as ctx:
                self._scan(Result(rc, "SECRET-STDOUT", "SECRET-STDERR"))
            self.assertIn(str(rc), str(ctx.exception))
            self.assertNotIn("SECRET", str(ctx.exception))

    def test_unparsable_stdout_raises(self):
        for rc in (0, 1):
            with self.assertRaises(osv.OsvError) as ctx:
                self._scan(Result(rc, "SECRET not json", ""))
            self.assertNotIn("SECRET", str(ctx.exception))

    def test_non_object_json_raises(self):
        with self.assertRaises(osv.OsvError):
            self._scan(Result(0, "[]", ""))

    def test_source_paths_become_relative_to_the_scanned_dir(self):
        report = _fixture()
        report["results"].append({"source": {"path": "/elsewhere/go.mod"},
                                  "packages": []})
        _, out = self._scan(Result(1, json.dumps(report), ""))
        self.assertEqual([r["source"]["path"] for r in out["results"]],
                         ["api/package-lock.json", "/elsewhere/go.mod"])


class AdvisoryTests(unittest.TestCase):
    def setUp(self):
        self.advs = osv.advisories(_fixture())

    def test_one_advisory_per_group(self):
        self.assertEqual(len(self.advs), 2)

    def test_groups_merge_aliases(self):
        first = self.advs[0]
        self.assertEqual(first.ids, frozenset({
            "GHSA-aaaa-bbbb-cccc", "OSV-2099-0001",
            "CVE-2099-0001", "CVE-2099-0002"}))
        self.assertNotIn("CVE-2099-0100", first.ids)
        self.assertEqual((first.package, first.version, first.ecosystem),
                         ("example-lib", "1.0.0", "npm"))
        self.assertEqual(first.source_path, "/work/src/api/package-lock.json")

    def test_vuln_aliases_join_even_when_group_has_none(self):
        second = self.advs[1]
        self.assertEqual(second.ids,
                         frozenset({"GHSA-dddd-eeee-ffff", "CVE-2099-0003"}))

    def test_fixed_versions_come_from_the_matching_package_only(self):
        self.assertEqual(self.advs[0].fixed, ["1.0.3", "1.1.0"])
        self.assertEqual(self.advs[1].fixed, ["2.4.1"])

    def test_advisories_carry_no_summary(self):
        self.assertNotIn("summary", [f.name for f in dataclasses.fields(osv.Advisory)])
        for adv in self.advs:
            for summary in SUMMARIES:
                self.assertNotIn(summary, repr(adv))

    def test_score_and_severity(self):
        self.assertEqual(self.advs[0].score, 9.8)
        self.assertEqual(self.advs[0].severity, "critical")
        self.assertIsNone(self.advs[1].score)
        self.assertEqual(self.advs[1].severity, "medium")

    def test_empty_report(self):
        self.assertEqual(osv.advisories({"results": []}), [])

    def test_fixed_versions_and_alias_ids_are_cut_to_100_characters(self):
        # P20: these are the advisory's own text, and they reach the
        # session's input.json; weekly._cves cuts its copy the same way.
        fixed, alias = "1." + "9" * 298, "ALIAS-" + "x" * 294
        report = {"results": [{"source": {"path": "package-lock.json"}, "packages": [{
            "package": {"name": "lib", "version": "1.0.0", "ecosystem": "npm"},
            "vulnerabilities": [{"id": "GHSA-long", "aliases": [alias], "affected": [{
                "package": {"name": "lib"}, "ranges": [{"events": [{"fixed": fixed}]}]}]}],
            "groups": [{"ids": ["GHSA-long"], "aliases": [alias], "max_severity": "8.0"}]}]}]}
        self.assertEqual((len(fixed), len(alias)), (300, 300))
        adv, = osv.advisories(report)
        self.assertEqual(adv.fixed, [fixed[:100]])
        self.assertEqual(adv.ids, frozenset({"GHSA-long", alias[:100]}))
        finding, = osv.cve_findings(_project(), [adv])[0]
        self.assertIn("Fixed in: " + fixed[:100], finding.detail)
        self.assertNotIn(fixed[:101], finding.detail)
        self.assertEqual(finding.ids, frozenset({"GHSA-long", alias[:100]}))


class SeverityTests(unittest.TestCase):
    def test_severity_from_cvss_score(self):
        for score, want in (("9.8", "critical"), ("9.0", "critical"),
                            ("8.9", "high"), ("7.0", "high"),
                            ("6.9", "medium"), ("4.0", "medium"),
                            ("3.9", "low"), ("0.1", "low")):
            self.assertEqual(osv.severity_class(score, []), want, score)

    def test_score_wins_over_database_specific(self):
        vulns = [{"database_specific": {"severity": "LOW"}}]
        self.assertEqual(osv.severity_class("9.5", vulns), "critical")

    def test_severity_falls_back_to_database_specific(self):
        def v(s):
            return {"database_specific": {"severity": s}}
        self.assertEqual(osv.severity_class("", [v("CRITICAL")]), "critical")
        self.assertEqual(osv.severity_class("", [v("high")]), "high")
        self.assertEqual(osv.severity_class("", [v("MODERATE")]), "medium")
        self.assertEqual(osv.severity_class("", [v("MEDIUM")]), "medium")
        self.assertEqual(osv.severity_class("", [v("LOW")]), "low")
        self.assertEqual(osv.severity_class("", [v("LOW"), v("HIGH")]), "high")

    def test_zero_negative_or_unparsable_score_counts_as_no_score(self):
        vulns = [{"database_specific": {"severity": "HIGH"}}]
        for bad in ("0", "0.0", "-1", "abc", "nan", None):
            self.assertEqual(osv.severity_class(bad, vulns), "high", bad)
            self.assertEqual(osv.severity_class(bad, []), "unknown", bad)

    def test_no_signal_is_unknown(self):
        self.assertEqual(osv.severity_class("", [{}]), "unknown")
        self.assertEqual(
            osv.severity_class("", [{"database_specific": {"severity": "weird"}}]),
            "unknown")
        self.assertEqual(
            osv.severity_class("", [{"database_specific": "not a dict"}]),
            "unknown")


class CveFindingsTests(unittest.TestCase):
    def test_unknown_severity_goes_to_weekly_only(self):
        advs = [_adv(["CVE-2099-0009"], severity="unknown", score=None),
                _adv(["CVE-2099-0010"], severity="medium", score=5.0),
                _adv(["CVE-2099-0011"], severity="low", score=1.0)]
        findings, weekly = osv.cve_findings(_project(), advs)
        self.assertEqual(findings, [])
        self.assertEqual(weekly, advs)

    def test_critical_and_high_become_findings(self):
        advs = osv.advisories(_fixture())
        findings, weekly = osv.cve_findings(_project(), advs)
        self.assertEqual(len(findings), 1)
        f = findings[0]
        self.assertEqual(f.kind, "cve")
        self.assertEqual(f.project, "demo")
        self.assertEqual(f.repo, "example-org/example-repo")
        self.assertEqual(f.key, "cve:example-org/example-repo:CVE-2099-0001")
        self.assertEqual(f.severity, "critical")
        self.assertEqual(f.ids, advs[0].ids)
        self.assertTrue(f.needs_proposal)
        self.assertEqual(f.url, "https://osv.dev/vulnerability/CVE-2099-0001")
        self.assertEqual(f.title, "example-lib 1.0.0: CVE-2099-0001")
        self.assertEqual(f.detail, "example-lib 1.0.0 (/work/src/api/package-lock.json). "
                                   "Fixed in: 1.0.3, 1.1.0")
        for summary in SUMMARIES:
            self.assertNotIn(summary, f.detail)
        self.assertEqual(weekly, [advs[1]])

    def test_advisories_sharing_a_key_merge_into_one_finding(self):
        a = _adv(["CVE-2099-0001", "GHSA-a"], package="lib-a", version="1.0.0",
                 severity="high", score=7.5, path="api/package-lock.json",
                 fixed=["1.0.1"])
        b = _adv(["CVE-2099-0001", "GHSA-b"], package="lib-a", version="2.0.0",
                 severity="critical", score=9.1, path="web/package-lock.json",
                 fixed=["2.0.1"])
        findings, weekly = osv.cve_findings(_project(), [a, b])
        self.assertEqual(weekly, [])
        self.assertEqual(len(findings), 1)
        f = findings[0]
        self.assertEqual(f.key, "cve:example-org/example-repo:CVE-2099-0001")
        self.assertEqual(f.ids, frozenset({"CVE-2099-0001", "GHSA-a", "GHSA-b"}))
        self.assertEqual(f.severity, "critical")
        for text in ("1.0.0", "2.0.0", "api/package-lock.json",
                     "web/package-lock.json", "1.0.1", "2.0.1"):
            self.assertIn(text, f.detail)

    def test_distinct_keys_stay_separate(self):
        a = _adv(["CVE-2099-0001"])
        b = _adv(["CVE-2099-0002"])
        findings, _ = osv.cve_findings(_project(), [a, b])
        self.assertEqual([f.key for f in findings],
                         ["cve:example-org/example-repo:CVE-2099-0001",
                          "cve:example-org/example-repo:CVE-2099-0002"])


def _tar(path, members):
    """members: list of (name, data bytes or None for a directory)."""
    with tarfile.open(path, "w:gz") as tf:
        for name, data in members:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tf.addfile(info)
            else:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))


class ExtractTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = self._tmp.name
        self.dest = os.path.join(self.base, "dest")
        os.mkdir(self.dest)
        self.archive = os.path.join(self.base, "a.tar.gz")

    def test_returns_the_single_top_level_directory(self):
        _tar(self.archive, [("repo-abc", None), ("repo-abc/f.txt", b"x")])
        top = osv.extract_tarball(self.archive, self.dest)
        self.assertEqual(top, os.path.join(os.path.abspath(self.dest), "repo-abc"))
        with open(os.path.join(top, "f.txt"), "rb") as fh:
            self.assertEqual(fh.read(), b"x")

    def test_more_than_one_top_level_entry_raises(self):
        # Raised inside the try, this OsvError is not one of the types its
        # except clause wraps, so it keeps its own message (P3).
        _tar(self.archive, [("one/a", b"1"), ("two/b", b"2")])
        with self.assertRaises(osv.OsvError) as ctx:
            osv.extract_tarball(self.archive, self.dest)
        self.assertEqual(str(ctx.exception), "tarball has 2 top-level entries, expected 1")

    def test_a_python_without_the_data_filter_is_refused_before_the_archive_opens(self):
        # P3: tarfile.data_filter came with Python 3.12 and was backported to
        # 3.11.4 and 3.10.12. The check is patched, so no interpreter is needed.
        _tar(self.archive, [("repo", None), ("repo/f.txt", b"x")])
        with mock.patch.object(osv, "_has_data_filter", return_value=False), \
                mock.patch.object(osv.tarfile, "open", wraps=tarfile.open) as opened:
            with self.assertRaises(osv.OsvError) as ctx:
                osv.extract_tarball(self.archive, self.dest)
        self.assertEqual(str(ctx.exception), "unpacking needs the tarfile data filter: "
                                             "Python 3.10.12+, 3.11.4+ or 3.12+")
        opened.assert_not_called()
        self.assertEqual(os.listdir(self.dest), [])

    def test_the_filter_check_reads_the_tarfile_module(self):
        self.assertIs(osv._has_data_filter(), hasattr(tarfile, "data_filter"))
        with mock.patch.object(osv, "tarfile", types.SimpleNamespace(open=tarfile.open)):
            self.assertFalse(osv._has_data_filter())

    def test_empty_archive_raises(self):
        _tar(self.archive, [])
        with self.assertRaises(osv.OsvError):
            osv.extract_tarball(self.archive, self.dest)

    def test_unreadable_archive_raises(self):
        with open(self.archive, "wb") as fh:
            fh.write(b"not a tar")
        with self.assertRaises(osv.OsvError):
            osv.extract_tarball(self.archive, self.dest)

    def test_tarball_extraction_rejects_absolute_and_parent_paths(self):
        outside = os.path.join(self.base, "outside")
        os.mkdir(outside)
        # Parent-relative member: refused, nothing escapes dest.
        _tar(self.archive, [("repo/ok.txt", b"ok"), ("../escape.txt", b"bad")])
        with self.assertRaises(osv.OsvError):
            osv.extract_tarball(self.archive, self.dest)
        self.assertFalse(os.path.exists(os.path.join(self.base, "escape.txt")))
        # Parent-relative below a plausible top-level name: the data filter refuses.
        _tar(self.archive, [("repo/../../escape2.txt", b"bad")])
        with self.assertRaises(osv.OsvError):
            osv.extract_tarball(self.archive, self.dest)
        self.assertFalse(os.path.exists(os.path.join(self.base, "escape2.txt")))
        # Absolute member: the leading slash is stripped, so it lands inside dest.
        abs_name = os.path.join(outside, "x")
        _tar(self.archive, [(abs_name, b"bad")])
        osv.extract_tarball(self.archive, self.dest)
        self.assertFalse(os.path.exists(abs_name))
        self.assertTrue(os.path.exists(os.path.join(self.dest, abs_name.lstrip("/"))))

    def test_symlink_pointing_outside_is_refused(self):
        with tarfile.open(self.archive, "w:gz") as tf:
            info = tarfile.TarInfo("repo/link")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tf.addfile(info)
        with self.assertRaises(osv.OsvError):
            osv.extract_tarball(self.archive, self.dest)


if __name__ == "__main__":
    unittest.main()
