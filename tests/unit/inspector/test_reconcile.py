import datetime
import unittest

from inspector import reconcile as rc
from inspector.model import Finding, IssueStatus, Limits
from inspector.state import Record, State

UTC = datetime.timezone.utc
T0 = datetime.datetime(2026, 12, 1, 1, 0, tzinfo=UTC)
REPO = "example-org/example-repo"
LIM = Limits()


def day(n):
    return T0 + datetime.timedelta(days=n)


def fnd(key="ci:a", kind="ci", ids=frozenset(), needs=False, project="p", **kw):
    return Finding(key=key, kind=kind, project=project, repo=REPO, title="t",
                   detail="d", url="u", ids=frozenset(ids), needs_proposal=needs, **kw)


def rec(**kw):
    base = dict(kind="ci", project="p", repo=REPO, status="active",
                first_seen=T0, last_seen=T0, status_changed=T0, posted=False,
                issue=None, ids=frozenset(), severity=None, title="t")
    base.update(kw)
    return Record(**base)


def run(state, obs, now, collected=(("p", "ci"),)):
    return rc.reconcile(state, obs, set(collected), now, LIM)


def keys(fs):
    return [f.key for f in fs]


class ReconcileTests(unittest.TestCase):
    def test_new_finding_is_posted_once(self):
        s = State()
        plan = run(s, [fnd(needs=True)], T0)
        self.assertEqual(keys(plan.post), ["ci:a"])
        self.assertEqual(keys(plan.propose), ["ci:a"])
        self.assertEqual(s.findings["ci:a"].status, "active")
        self.assertFalse(s.findings["ci:a"].posted)  # reconcile never sets posted
        s.mark_posted("ci:a")
        plan = run(s, [fnd()], day(1))
        self.assertEqual(plan.post, [])
        self.assertEqual(s.findings["ci:a"].last_seen, day(1))

    def test_new_finding_without_proposal_not_in_propose(self):
        plan = run(State(), [fnd()], T0)
        self.assertEqual(keys(plan.post), ["ci:a"])
        self.assertEqual(plan.propose, [])

    def test_resolved_finding_reposts_when_seen_again(self):
        s = State()
        run(s, [fnd()], T0)
        s.mark_posted("ci:a")
        run(s, [], day(1))
        self.assertEqual(s.findings["ci:a"].status, "resolved")
        self.assertEqual(s.findings["ci:a"].status_changed, day(1))
        plan = run(s, [fnd(needs=True)], day(2))
        self.assertEqual(keys(plan.post), ["ci:a"])
        self.assertEqual(keys(plan.propose), ["ci:a"])
        r = s.findings["ci:a"]
        self.assertEqual((r.status, r.posted), ("active", False))

    def test_declined_finding_stays_silent(self):
        for status in ("declined", "expired"):
            s = State()
            s.findings["ci:a"] = rec(status=status, status_changed=day(0))
            plan = run(s, [fnd(needs=True)], day(90))
            self.assertEqual((plan.post, plan.propose), ([], []))
            self.assertEqual(s.findings["ci:a"].status, status)
            self.assertEqual(s.findings["ci:a"].last_seen, day(90))

    def test_declined_cve_reraised_after_30_days(self):
        for status in ("declined", "expired"):
            s = State()
            s.findings["cve:x"] = rec(kind="cve", status=status, status_changed=T0,
                                      ids=frozenset({"CVE-1"}), posted=True,
                                      issue=REPO + "#4")
            f = fnd("cve:x", "cve", {"CVE-1"}, needs=True)
            plan = run(s, [f], day(29), collected=(("p", "cve"),))
            self.assertEqual(plan.post, [])
            plan = run(s, [f], day(30), collected=(("p", "cve"),))
            self.assertEqual(keys(plan.post), ["cve:x"])
            self.assertEqual(keys(plan.propose), ["cve:x"])
            r = s.findings["cve:x"]
            self.assertEqual((r.status, r.posted, r.issue, r.status_changed),
                             ("active", False, None, day(30)))

    def test_failed_collection_keeps_findings_active(self):
        s = State()
        run(s, [fnd()], T0)
        run(s, [], day(1), collected=())
        self.assertEqual(s.findings["ci:a"].status, "active")
        run(s, [], day(2), collected=(("p", "stalled"), ("q", "ci")))
        self.assertEqual(s.findings["ci:a"].status, "active")
        run(s, [], day(3), collected=(("p", "ci"),))
        self.assertEqual(s.findings["ci:a"].status, "resolved")

    def test_cve_matches_by_alias_overlap(self):
        s = State()
        run(s, [fnd("cve:1", "cve", {"GHSA-a", "CVE-1"}, needs=True)], T0, (("p", "cve"),))
        s.mark_posted("cve:1")
        plan = run(s, [fnd("cve:2", "cve", {"CVE-1", "GO-2"}, needs=True)], day(1), (("p", "cve"),))
        self.assertEqual(plan.post, [])
        self.assertEqual(list(s.findings), ["cve:1"])
        self.assertEqual(s.findings["cve:1"].ids, frozenset({"GHSA-a", "CVE-1", "GO-2"}))
        # No overlap in another repo: a separate record.
        other = Finding("cve:3", "cve", "p", "example-org/other", "t", "d", "u",
                        ids=frozenset({"CVE-1"}))
        run(s, [other], day(2), (("p", "cve"),))
        self.assertEqual(set(s.findings), {"cve:1", "cve:3"})

    def test_cve_overlap_returned_finding_uses_existing_key(self):
        s = State()
        run(s, [fnd("cve:1", "cve", {"CVE-1"})], T0, (("p", "cve"),))
        s.findings["cve:1"].status = "resolved"
        plan = run(s, [fnd("cve:2", "cve", {"CVE-1", "GO-2"})], day(1), (("p", "cve"),))
        self.assertEqual(keys(plan.post), ["cve:1"])
        self.assertEqual(plan.post[0].ids, frozenset({"CVE-1", "GO-2"}))

    def test_deferred_proposal_retried_next_run(self):
        s = State()
        plan = run(s, [fnd("ci:a", needs=True), fnd("ci:b", needs=True)], T0)
        self.assertEqual(keys(plan.propose), ["ci:a", "ci:b"])
        # a was posted and got an issue; b was deferred (not posted).
        s.mark_posted("ci:a")
        s.set_issue("ci:a", REPO + "#1")
        plan = run(s, [fnd("ci:a", needs=True), fnd("ci:b", needs=True)], day(1))
        self.assertEqual(keys(plan.post), ["ci:b"])
        self.assertEqual(keys(plan.propose), ["ci:b"])

    def test_posted_without_issue_is_proposed_again(self):
        s = State()
        run(s, [fnd(needs=True)], T0)
        s.mark_posted("ci:a")  # posted, but issue creation failed
        plan = run(s, [fnd(needs=True)], day(1))
        self.assertEqual(plan.post, [])
        self.assertEqual(keys(plan.propose), ["ci:a"])

    def test_bookkeeping_kinds_not_resolved_by_absence(self):
        s = State()
        s.findings["cveissue:1"] = rec(kind="cveissue", issue=REPO + "#5")
        s.findings["suggestion:1"] = rec(kind="suggestion", issue=REPO + "#6")
        run(s, [], day(1), collected=(("p", "cveissue"), ("p", "suggestion")))
        self.assertEqual(s.findings["cveissue:1"].status, "active")
        self.assertEqual(s.findings["suggestion:1"].status, "active")

    def test_suggestion_dropped_after_7_days(self):
        s = State()
        s.findings["suggestion:1"] = rec(kind="suggestion")
        s.findings["suggestion:2"] = rec(kind="suggestion", issue=REPO + "#6")
        run(s, [], day(6))
        self.assertIn("suggestion:1", s.findings)
        run(s, [], day(7))
        self.assertNotIn("suggestion:1", s.findings)
        self.assertIn("suggestion:2", s.findings)

    def test_resolved_dropped_after_30_days(self):
        s = State()
        s.findings["ci:a"] = rec(status="resolved", status_changed=T0)
        run(s, [], day(29))
        self.assertIn("ci:a", s.findings)
        run(s, [], day(30))
        self.assertNotIn("ci:a", s.findings)

    def test_resolved_seen_again_not_dropped(self):
        s = State()
        s.findings["ci:a"] = rec(status="resolved", status_changed=T0)
        run(s, [fnd()], day(40))
        self.assertEqual(s.findings["ci:a"].status, "active")


def closed(reason):
    return IssueStatus("CLOSED", reason, (), None, None)


class SyncIssueStatusTests(unittest.TestCase):
    def test_not_planned_close_marks_declined(self):
        s = State()
        s.findings["ci:a"] = rec(issue=REPO + "#1", posted=True)
        s.findings["ci:b"] = rec(issue=REPO + "#2", status="expired")
        s.findings["ci:c"] = rec(issue=REPO + "#3")
        rc.sync_issue_status(s, {REPO + "#1": closed("NOT_PLANNED"),
                                 REPO + "#2": closed("NOT_PLANNED"),
                                 REPO + "#3": IssueStatus("OPEN", None)}, day(2))
        self.assertEqual(s.findings["ci:a"].status, "declined")
        self.assertEqual(s.findings["ci:a"].status_changed, day(2))
        self.assertEqual(s.findings["ci:b"].status, "expired")
        self.assertEqual(s.findings["ci:c"].status, "active")

    def test_completed_issue_reraises_persisting_finding(self):
        s = State()
        s.findings["ci:a"] = rec(issue=REPO + "#1", posted=True)
        rc.sync_issue_status(s, {REPO + "#1": closed("COMPLETED")}, day(2))
        r = s.findings["ci:a"]
        self.assertEqual((r.posted, r.issue, r.status), (False, None, "active"))
        plan = run(s, [fnd(needs=True)], day(3))
        self.assertEqual(keys(plan.post), ["ci:a"])
        self.assertEqual(keys(plan.propose), ["ci:a"])

    def test_repeated_sync_keeps_declined_clock(self):
        s = State()
        s.findings["cve:x"] = rec(kind="cve", issue=REPO + "#1", ids=frozenset({"CVE-1"}))
        st = {REPO + "#1": closed("NOT_PLANNED")}
        rc.sync_issue_status(s, st, day(2))
        rc.sync_issue_status(s, st, day(5))
        self.assertEqual(s.findings["cve:x"].status_changed, day(2))
        plan = run(s, [fnd("cve:x", "cve", {"CVE-1"})], day(32), collected=(("p", "cve"),))
        self.assertEqual(keys(plan.post), ["cve:x"])

    def test_completed_close_resolves_declined_and_expired(self):
        for status in ("declined", "expired"):
            s = State()
            s.findings["ci:a"] = rec(issue=REPO + "#1", posted=True, status=status)
            rc.sync_issue_status(s, {REPO + "#1": closed("COMPLETED")}, day(2))
            r = s.findings["ci:a"]
            self.assertEqual((r.status, r.status_changed, r.posted, r.issue),
                             ("resolved", day(2), False, None))
            plan = run(s, [fnd(needs=True)], day(3))
            self.assertEqual(keys(plan.post), ["ci:a"])

    def test_cveissue_deleted_when_issue_closed(self):
        s = State()
        s.findings["cveissue:1"] = rec(kind="cveissue", issue=REPO + "#5")
        s.findings["cveissue:2"] = rec(kind="cveissue", issue=REPO + "#6")
        s.findings["cveissue:3"] = rec(kind="cveissue", issue=REPO + "#7")
        rc.sync_issue_status(s, {REPO + "#5": closed("COMPLETED"),
                                 REPO + "#6": closed("NOT_PLANNED"),
                                 REPO + "#7": IssueStatus("OPEN", None)}, day(1))
        self.assertEqual(list(s.findings), ["cveissue:3"])

    def test_untracked_status_ignored(self):
        s = State()
        s.findings["ci:a"] = rec(issue=REPO + "#1")
        rc.sync_issue_status(s, {REPO + "#99": closed("COMPLETED")}, day(1))
        self.assertEqual(s.findings["ci:a"].issue, REPO + "#1")


if __name__ == "__main__":
    unittest.main()
