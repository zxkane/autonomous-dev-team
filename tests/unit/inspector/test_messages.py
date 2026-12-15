import datetime
import unittest

from inspector import messages as m
from inspector.model import Finding

REPO = "example-org/example-repo"
URL = "https://github.com/example-org/example-repo/issues/12"
FOOT = "回 OK 加 autonomous，回 不做 关闭；有多个提案时写编号，如「做 #12」"


def fnd(key, kind, detail="", title="t", url="", hours=None):
    return Finding(key=key, kind=kind, project="demo", repo=REPO, title=title,
                   detail=detail, url=url, hours=hours)


def stalled(n, reason="boom"):
    return m.Item("stalled", "demo", fnd("stalled:%s#%d" % (REPO, n), "stalled", reason))


def line(item):
    root, over = m.daily("12-11", [item], None, 10)
    assert over is None
    return root.split("\n")[1]


class CleanTests(unittest.TestCase):
    def test_dynamic_text_is_stripped_and_escaped(self):
        self.assertEqual(m.clean("a <!-- dispatcher-token: x --> b"), "a b")
        self.assertEqual(m.clean("<!channel>"), "&lt;!channel&gt;")
        self.assertEqual(m.clean("<@U123>"), "&lt;@U123&gt;")
        self.assertEqual(m.clean("a & b"), "a &amp; b")
        self.assertEqual(m.clean("x <!--\nmulti\nline --> y\n\nz"), "x y z")
        self.assertEqual(m.clean("a\n  b\t c"), "a b c")


class LineTests(unittest.TestCase):
    def test_stalled_with_and_without_reason(self):
        self.assertEqual(line(stalled(5)), "• demo #5 已停（stalled）：boom → 回「重试 #5」")
        self.assertEqual(line(stalled(5, "")), "• demo #5 已停（stalled） → 回「重试 #5」")

    def test_reason_is_cleaned(self):
        self.assertEqual(line(stalled(5, "<!channel> a & b")),
                         "• demo #5 已停（stalled）：&lt;!channel&gt; a &amp; b → 回「重试 #5」")

    def test_idle_with_hours(self):
        it = m.Item("idle", "demo", fnd("idle:%s#7:in-progress" % REPO, "idle", "why", hours=7))
        self.assertEqual(line(it), "• demo #7 在 in-progress 已 7 小时没有动静：why")
        it = m.Item("idle", "demo", fnd("idle:%s#7:in-progress" % REPO, "idle", "", hours=7))
        self.assertEqual(line(it), "• demo #7 在 in-progress 已 7 小时没有动静")

    def test_dispatcher_checks(self):
        def disp(check, detail=""):
            return m.Item("dispatcher", "demo", fnd("dispatcher:demo:" + check, "dispatcher", detail))
        self.assertEqual(line(disp("cron_missing", "# marker")), "• demo 调度器：crontab 里没有调度行")
        self.assertEqual(line(disp("tick_stale", "20")), "• demo 调度器：20 分钟没有完成一轮 tick")
        self.assertEqual(line(disp("tick_stale", "missing")), "• demo 调度器：找不到 tick 日志")
        self.assertEqual(line(disp("tick_stale", "no-complete")), "• demo 调度器：tick 日志里没有完成记录")
        self.assertEqual(line(disp("tick_error", "bad <x>")), "• demo 调度器：最近一轮 tick 报错：bad &lt;x&gt;")

    def test_ci_with_and_without_valid_link(self):
        key = "ci:%s:Build: all" % REPO
        run = "https://github.com/example-org/example-repo/actions/runs/1"
        ok = m.Item("ci", "demo", fnd(key, "ci", url=run))
        self.assertEqual(line(ok), "• demo main 上「Build: all」失败（<%s|运行记录>）" % run)
        for bad in ("http://x/1", "https://x/a b", "https://x/<a>", "https://x/a|b", ""):
            it = m.Item("ci", "demo", fnd(key, "ci", url=bad))
            self.assertEqual(line(it), "• demo main 上「Build: all」失败（运行记录）")

    def test_ci_with_proposal(self):
        it = m.Item("ci", "demo", fnd("ci:%s:CI" % REPO, "ci", url="https://x/1"),
                    issue_url=URL, issue_no=12, state="reviewed")
        self.assertEqual(line(it), "• demo main 上「CI」失败（<https://x/1|运行记录>） → 提案 <%s|#12>（评审通过）" % URL)

    def test_proposal_states(self):
        base = fnd("ci:%s:CI" % REPO, "ci", url="")
        texts = {"reviewed": "评审通过",
                 "pending": "评审未完成，明天重试", "review-stuck": "两次没评审完，需要你看日志"}
        for code, text in texts.items():
            it = m.Item("ci", "demo", base, issue_url=URL, issue_no=12, state=code)
            self.assertTrue(line(it).endswith(" → 提案 <%s|#12>（%s）" % (URL, text)), code)
        it = m.Item("ci", "demo", base, state="create-retry")
        self.assertTrue(line(it).endswith(" → 提案未建成，明天重试"))
        it = m.Item("ci", "demo", base, state="create-stuck")
        self.assertTrue(line(it).endswith(" → 提案两次没建成，需要你看日志"))
        it = m.Item("ci", "demo", base, state="update-retry")
        self.assertTrue(line(it).endswith(" → 提案未更新，明天重试"))
        it = m.Item("ci", "demo", base, state="update-stuck")
        self.assertTrue(line(it).endswith(" → 提案两次没更新成，需要你看日志"))
        it = m.Item("ci", "demo", base, issue_url=URL, issue_no=12)
        self.assertTrue(line(it).endswith(" → 提案 <%s|#12>" % URL))
        it = m.Item("ci", "demo", base)
        self.assertTrue(line(it).endswith("（运行记录）"))
        with self.assertRaises(ValueError):
            line(m.Item("ci", "demo", base, state="bogus"))

    def test_proposal_link_invalid_url_renders_number_only(self):
        it = m.Item("ci", "demo", fnd("ci:%s:CI" % REPO, "ci"), issue_url="javascript:x",
                    issue_no=12, state="reviewed")
        self.assertTrue(line(it).endswith(" → 提案 #12（评审通过）"))

    def test_one_cve_line_per_project(self):
        def cve(proj, i, **kw):
            f = fnd("cve:%s:CVE-%d" % (REPO, i), "cve")
            return m.Item("cve", proj, f, **kw)
        items = [cve("a", 1, issue_url=URL, issue_no=12, state="pending"), cve("a", 2), cve("b", 3)]
        root, over = m.daily("12-11", items, None, 10)
        lines = root.split("\n")
        self.assertEqual(lines[0], "巡检 12-11：2 项新发现")
        self.assertEqual(lines[1], "• a 依赖有 2 个高危/严重漏洞 → 提案 <%s|#12>（评审未完成，明天重试）" % URL)
        self.assertEqual(lines[2], "• b 依赖有 1 个高危/严重漏洞")
        self.assertEqual(lines[3], FOOT)

    def test_cve_line_takes_its_link_from_a_linked_member(self):
        # A batch proposal may leave an advisory to tomorrow's update (P9): the
        # project's line still links the proposal, whichever item comes first.
        def cve(i, **kw):
            return m.Item("cve", "a", fnd("cve:%s:CVE-%d" % (REPO, i), "cve"), state="reviewed",
                          **kw)
        items = [cve(1), cve(2, issue_url=URL, issue_no=12)]
        root, _ = m.daily("12-11", items, None, 10)
        self.assertEqual(root.split("\n")[1],
                         "• a 依赖有 2 个高危/严重漏洞 → 提案 <%s|#12>（评审通过）" % URL)

    def test_cve_held(self):
        items = [m.Item("cve_held", "a", None, issue_no=9), m.Item("cve_held", "a", None, issue_no=9)]
        self.assertEqual(line(items[0]), "• a 又发现 1 个高危/严重漏洞，等 #9 关闭后再提")
        root, _ = m.daily("12-11", items, None, 10)
        self.assertEqual(root.split("\n")[1], "• a 又发现 2 个高危/严重漏洞，等 #9 关闭后再提")

    def test_fetch_failed(self):
        self.assertEqual(line(m.Item("fetch_failed", "demo", stage="issues <x>")),
                         "• demo 数据读取失败：issues &lt;x&gt;（详见日志）")  # unknown: as is
        for code, label in (("ci", "CI 运行记录"), ("issues", "issue 列表"),
                            ("dispatcher", "调度器"), ("osv", "CVE 扫描"),
                            ("proposals", "提案"), ("rereview", "复评")):
            self.assertEqual(line(m.Item("fetch_failed", "demo", stage=code)),
                             "• demo 数据读取失败：%s（详见日志）" % label)

    def test_every_stage_code_has_a_label(self):
        for code in ("start", "token", "state", "collect", "reconcile", "proposals", "post",
                     "save"):
            self.assertNotEqual(m.stage_label(code), code, code)

    def test_unknown_kind(self):
        with self.assertRaises(ValueError):
            line(m.Item("nope", "demo"))


class DailyTests(unittest.TestCase):
    def test_daily_message_fits_10_lines_with_overflow(self):
        items = [stalled(n) for n in range(1, 16)]
        root, over = m.daily("12-11", items, None, 10)
        lines = root.split("\n")
        self.assertLessEqual(len(lines), 10)
        self.assertEqual(lines[0], "巡检 12-11：15 项新发现")
        self.assertEqual(lines[-1], "另有 7 项，见线程")
        self.assertEqual(len(lines), 10)
        over_lines = over.split("\n")
        self.assertEqual(len(over_lines), 7)
        self.assertEqual(over_lines[0], line(stalled(9)))
        self.assertEqual(over_lines[-1], line(stalled(15)))

    def test_everything_fits_no_overflow(self):
        root, over = m.daily("12-11", [stalled(n) for n in range(1, 10)], None, 10)
        self.assertIsNone(over)
        self.assertEqual(len(root.split("\n")), 10)

    def test_template_order(self):
        items = [m.Item("fetch_failed", "p", stage="s"),
                 m.Item("ci", "p", fnd("ci:%s:CI" % REPO, "ci")),
                 m.Item("dispatcher", "p", fnd("dispatcher:p:cron_missing", "dispatcher")),
                 m.Item("idle", "p", fnd("idle:%s#2:ready" % REPO, "idle", hours=8)),
                 stalled(1)]
        root, _ = m.daily("12-11", items, None, 20)
        body = root.split("\n")[1:]
        self.assertIn("已停", body[0])
        self.assertIn("没有动静", body[1])
        self.assertIn("调度器", body[2])
        self.assertIn("main 上", body[3])
        self.assertIn("数据读取失败", body[4])

    def test_empty_returns_none(self):
        self.assertEqual(m.daily("12-11", [], None, 10), (None, None))

    def test_cap_note_stays_in_root(self):
        note = m.cap_note(2, 3)
        self.assertEqual(note, "• 另有 2 个提案今天已达上限（3 个），明天继续")
        root, over = m.daily("12-11", [stalled(n) for n in range(1, 16)], note, 10)
        lines = root.split("\n")
        self.assertEqual(len(lines), 10)
        self.assertEqual(lines[-2], "另有 8 项，见线程")
        self.assertEqual(lines[-1], note)
        self.assertEqual(len(over.split("\n")), 8)
        root, over = m.daily("12-11", [], note, 10)
        self.assertEqual(root.split("\n")[1], note)

    def test_footer_only_with_proposals(self):
        root, _ = m.daily("12-11", [stalled(1)], None, 10)
        self.assertNotIn(FOOT, root)
        linked = m.Item("ci", "demo", fnd("ci:%s:CI" % REPO, "ci"), issue_url=URL, issue_no=12)
        root, _ = m.daily("12-11", [stalled(1), linked], None, 10)
        self.assertEqual(root.split("\n")[-1], FOOT)
        # a CI run link alone is not a proposal link
        root, _ = m.daily("12-11", [m.Item("ci", "demo", fnd("ci:%s:CI" % REPO, "ci", url="https://x/1"))], None, 10)
        self.assertNotIn(FOOT, root)

    def test_footer_placement_in_root_vs_overflow(self):
        linked = m.Item("ci", "demo", fnd("ci:%s:CI" % REPO, "ci"), issue_url=URL, issue_no=12)
        # link in root only
        items = [stalled(n) for n in range(1, 6)] + [linked]
        root, over = m.daily("12-11", items, None, 5)
        self.assertEqual(len(root.split("\n")), 5)
        self.assertNotIn(FOOT, root)
        self.assertTrue(over.endswith(FOOT))
        # link in the root lines: footer in root, none in overflow
        cves = [m.Item("cve", "p%d" % n, fnd("cve:%s:CVE-%d" % (REPO, n), "cve")) for n in range(6)]
        root, over = m.daily("12-11", [linked] + cves, None, 6)
        self.assertEqual(len(root.split("\n")), 6)
        self.assertEqual(root.split("\n")[-1], FOOT)
        self.assertNotIn(FOOT, over)


class OtherMessageTests(unittest.TestCase):
    def test_simple_messages(self):
        self.assertEqual(m.failure("collect", "bad <x>", "/tmp/l.log"),
                         "巡检失败（采集）：bad &lt;x&gt;。日志：/tmp/l.log")
        self.assertEqual(m.failure("later-stage", "e", "/l"), "巡检失败（later-stage）：e。日志：/l")
        self.assertEqual(m.sessions_stopped("token_mint_failed <x>"),
                         "提案会话没有运行：token_mint_failed &lt;x&gt;")
        self.assertEqual(m.rereview(12, "reviewed"), "#12 复评：评审通过")
        self.assertEqual(m.rereview(12, "closed"), "#12 复评：没有通过的评审记录，已关闭，之后重新提案")
        with self.assertRaises(ValueError):
            m.rereview(12, "needs-decision")
        with self.assertRaises(ValueError):
            m.rereview(12, "create-retry")
        self.assertEqual(m.watchdog_stale(30, "12-10 09:00", "东京"),
                         "巡检已 30 小时没有成功运行（最后一次 12-10 09:00），请检查东京上的巡检 cron")
        self.assertEqual(m.watchdog_unreachable("timeout", "东京"), "读不到巡检状态（timeout），请检查东京")
        self.assertEqual(m.watchdog_missing("东京"), "找不到巡检的成功记录，请检查东京上的巡检 cron")
        self.assertEqual(m.watchdog_missing("a<b>"), "找不到巡检的成功记录，请检查a&lt;b&gt;上的巡检 cron")
        self.assertEqual(m.watchdog_future("12-12 01:11", "东京"),
                         "巡检的最后成功时间（12-12 01:11）在未来，两台主机的时钟可能不一致，"
                         "请检查东京和看门狗所在主机的时钟")
        self.assertEqual(m.watchdog_future("<t>", "a<b>"),
                         "巡检的最后成功时间（&lt;t&gt;）在未来，两台主机的时钟可能不一致，"
                         "请检查a&lt;b&gt;和看门狗所在主机的时钟")

    def test_review_failed_suffix(self):
        it = m.Item("suggestion", "demo", fnd("k1", "suggestion", title="t"),
                    state="review-failed", note="「Bump x」卡在 team review")
        self.assertEqual(m._line(it), ("• 建议：t → 没建：「Bump x」卡在 team review，要点见线程", False))
        it = m.Item("suggestion", "demo", fnd("k1", "suggestion", title="t"), state="review-failed")
        with self.assertRaises(ValueError):
            m._proposal(it)

    def test_rereview_unchanged_and_closed(self):
        self.assertEqual(m.rereview(12, "unchanged"), "#12 复评：没过评审，issue 没改，要点见线程")
        self.assertEqual(m.rereview(12, "closed"), "#12 复评：没有通过的评审记录，已关闭，之后重新提案")

    def test_stage_text(self):
        self.assertEqual(m.stage_text(True, False), "plan-eng-review")
        self.assertEqual(m.stage_text(False, True), "team review")
        self.assertEqual(m.stage_text(True, True), "plan-eng-review 和 team review")

    def test_stuck_at_cuts_but_leaves_the_escaping_to_the_line(self):
        # An Item's note is raw text, escaped once when the line is rendered.
        self.assertEqual(m.stuck_at("T", "team review"), "「T」卡在 team review")
        self.assertEqual(m.stuck_at("x" * 70, "s"), "「%s…」卡在 s" % ("x" * 60))
        self.assertEqual(m.stuck_at("a<b", "s"), "「a<b」卡在 s")
        self.assertEqual(m.stuck_at("<" * 70, "s"), "「%s…」卡在 s" % ("<" * 60))
        self.assertEqual(m.stuck_at(" a\n <!-- x --> b ", "team  review"), "「a b」卡在 team review")
        it = m.Item("suggestion", "demo", fnd("k1", "suggestion", title="t"), state="review-failed",
                    note=m.stuck_at("A & B <c>" + "<" * 60, "team review"))
        line, _ = m._line(it)  # the cut keeps 60 visible characters: 9, then 51 of the "<"
        self.assertEqual(line, "• 建议：t → 没建：「A &amp; B &lt;c&gt;%s…」卡在 team review，要点见线程"
                         % ("&lt;" * 51))

    def test_review_note(self):
        self.assertEqual(
            m.review_note("T", created=True, code="review", points=["a"],
                          stage="team review", retry="12-20"),
            "「T」没建：卡在 team review；证据不变时 12-20 再试\n• a")
        self.assertEqual(m.review_note("T", created=False, code="invalid"),
                         "「T」没改：会话没有留下完整的评审结果")
        self.assertEqual(m.review_note("T", created=True, code="unavailable", responded=2, needed=3),
                         "「T」没建：评审面板只有 2 个成员回复（至少要 3 个）")
        out = m.review_note("T", created=True, code="check", points=["p%d" % i for i in range(10)])
        lines = out.split("\n")
        self.assertEqual(lines[1:], ["• p%d" % i for i in range(8)] + ["（另有 2 条）"])
        long = m.review_note("T", created=True, code="github", points=["<" + "y" * 400])
        self.assertEqual(long.split("\n")[1], "• &lt;" + "y" * 299 + "…")
        with self.assertRaises(KeyError):
            m.review_note("T", created=True, code="nope")

    def test_review_note_for_a_refused_key_or_owner_feedback(self):
        # R3: the approved wording, not the content check's
        self.assertEqual(m.review_note("T", created=True, code="key"),
                         "「T」没建：发现的键含不能写进 issue 的字符，没有写入")
        self.assertEqual(m.review_note("T", created=False, code="owner-feedback"),
                         "「T」没改：草稿新加或改动了 Owner feedback 段，没有写入")

    def test_rereview_closed_as_a_duplicate(self):
        # R4: the approved wording
        self.assertEqual(m.rereview(12, "closed-duplicate"),
                         "#12 复评：没有通过的评审记录，同一发现另有 issue，已按重复关闭")

    def test_dates_render_in_configured_timezone(self):
        when = datetime.datetime(2026, 12, 11, 23, 30, tzinfo=datetime.timezone.utc)
        self.assertEqual(m.date_label(when, "Asia/Shanghai"), "12-12")
        self.assertEqual(m.date_label(when, "UTC"), "12-11")
        self.assertEqual(m.time_label(when, "Asia/Shanghai"), "12-12 07:30")
        with self.assertRaises(ValueError):
            m.date_label(datetime.datetime(2026, 12, 11), "UTC")

    def test_weekly_with_suggestion_items(self):
        s1 = m.Item("suggestion", "demo", fnd("k1", "suggestion", title="Add <b> tests"),
                    issue_url=URL, issue_no=12, state="reviewed")
        s2 = m.Item("suggestion_config", "demo", fnd("k2", "suggestion", title="Raise idle limit"))
        text = m.weekly("12-04 ~ 12-11", ["merged 5", "a <!-- x --> & b"], [s1, s2])
        self.assertEqual(text.split("\n"), [
            "周报 12-04 ~ 12-11", "merged 5", "a &amp; b",
            "• 建议：Add &lt;b&gt; tests → 提案 <%s|#12>（评审通过）" % URL,
            "• 建议（只改本机配置）：Raise idle limit", FOOT])
        text = m.weekly("12-04 ~ 12-11", ["x"], [s2])
        self.assertEqual(text.split("\n"), ["周报 12-04 ~ 12-11", "x", "• 建议（只改本机配置）：Raise idle limit"])


class WeeklyLayoutTests(unittest.TestCase):
    def sugg(self, n=1, linked=False):
        return [m.Item("suggestion", "demo", fnd("k%d" % i, "suggestion", title="S%d" % i),
                       **({"issue_url": URL, "issue_no": 12, "state": "reviewed"} if linked else {}))
                for i in range(n)]

    def test_range_label_uses_the_configured_timezone(self):
        start = datetime.datetime(2026, 12, 4, 20, 0, tzinfo=datetime.timezone.utc)
        end = datetime.datetime(2026, 12, 11, 20, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(m.range_label(start, end, "UTC"), "12-04 ~ 12-11")
        self.assertEqual(m.range_label(start, end, "Asia/Shanghai"), "12-05 ~ 12-12")
        with self.assertRaises(ValueError):
            m.range_label(start.replace(tzinfo=None), end, "UTC")

    def test_root_that_fits_moves_nothing(self):
        root, moved = m.weekly_root("12-04 ~ 12-11", ["a", "b"], self.sugg(1), [], 10)
        self.assertEqual(root.split("\n"), ["周报 12-04 ~ 12-11", "a", "b", "• 建议：S0"])
        self.assertEqual(moved, [])

    def test_last_summary_lines_move_when_the_root_is_full(self):
        summary = ["s%d" % i for i in range(8)]
        root, moved = m.weekly_root("12-04 ~ 12-11", summary, self.sugg(3, linked=True),
                                    ["提案会话没有运行：x"], 10)
        lines = root.split("\n")
        self.assertEqual(len(lines), 10)
        self.assertEqual(lines[0], "周报 12-04 ~ 12-11")
        self.assertEqual(lines[-2], FOOT)  # footer closes the suggestions
        self.assertEqual(lines[-1], "提案会话没有运行：x")
        self.assertEqual(lines[1:5], ["s0", "s1", "s2", "s3"])  # 1 + 4 + 3 + footer + extra
        self.assertEqual(moved, ["s%d" % i for i in range(4, 8)])

    def test_suggestions_stay_even_with_no_room_for_summary(self):
        root, moved = m.weekly_root("w", ["a"], self.sugg(3), [], 4)
        self.assertEqual(root.split("\n"), ["周报 w", "• 建议：S0", "• 建议：S1", "• 建议：S2"])
        self.assertEqual(moved, ["a"])

    def test_root_agrees_with_weekly_when_nothing_moves(self):
        items = self.sugg(1, linked=True)
        root, _ = m.weekly_root("w", ["a"], items, [], 10)
        self.assertEqual(root, m.weekly("w", ["a"], items))

    def test_details_reply_cleans_lines_and_drops_empty_ones(self):
        text = m.weekly_details(["moved <!-- x --> & y"], ["", "细节 <@U1>", "  "])
        self.assertEqual(text, "moved &amp; y\n细节 &lt;@U1&gt;")
        self.assertIsNone(m.weekly_details([], ["", " "]))

    def test_details_reply_is_cut_at_a_line_boundary(self):
        lines = ["x" * 99] * 200
        text = m.weekly_details([], lines)
        self.assertLessEqual(len(text), 8000)
        self.assertTrue(text.endswith("\n（细节过长，已截断）"))
        body = text.split("\n")[:-1]
        self.assertTrue(all(line == "x" * 99 for line in body))
        self.assertLess(len(body), 200)
        short = m.weekly_details([], ["x" * 99] * 10)
        self.assertNotIn("截断", short)

    def test_details_reply_cuts_a_single_huge_line(self):
        text = m.weekly_details([], ["y" * 20000])
        self.assertLessEqual(len(text), 8000)
        self.assertTrue(text.endswith("（细节过长，已截断）"))

    def test_deferred_suggestion_has_no_link_and_a_reason(self):
        item = m.Item("suggestion", "demo", fnd("k", "suggestion", title="T"),
                      issue_url=URL, issue_no=12, state="deferred")
        text = m.weekly("w", [], [item])
        self.assertEqual(text.split("\n"), ["周报 w", "• 建议：T → 今天已达新建上限，没有建提案"])

    def test_fallback_summary_is_deterministic_and_left_for_weekly_to_clean(self):
        metrics = {
            "projects": [
                {"id": "al<pha>", "merged_prs": 3, "dependabot_merged": 1, "excluded_merged": 2,
                 "completed_issues": [4, 5], "median_hours_to_merge": 5.5,
                 "ci": {"runs": 8, "failed": 2, "first_run_at": "2026-12-09T00:00:00Z"},
                 "errors": ["ci", "weird"]},
                {"id": "beta", "merged_prs": None, "dependabot_merged": None,
                 "excluded_merged": None, "completed_issues": None,
                 "median_hours_to_merge": None, "ci": None, "errors": ["merged_prs"]}],
            "host": {"disks": [{"path": "/data", "used_pct": 41.0}, {"path": "/", "used_pct": None}],
                     "state_dirs": 5,
                     "worktrees": [{"project": "alpha", "linked": 3, "prunable": 1},
                                   {"project": "beta", "linked": None, "prunable": None}],
                     "errors": ["disk:/", "worktrees:beta"]},
            "daily_runs": {"ok": 6, "failed": 1}}
        self.assertEqual(m.weekly_fallback_lines(metrics), [
            "• al<pha>：合并 3 个 PR（另有 Dependabot 1 个），完成 2 个流水线 issue，"
            "加 autonomous 到合并中位 5.5 小时，main CI 失败 2/8；数据读取失败：CI 运行记录、weird",
            "• beta：数据读取失败：合并的 PR",
            "• 主机：磁盘 /data 41%；状态目录 5 个；worktree alpha 3 个（可清理 1）；"
            "读取失败：磁盘 /、worktree beta",
            "• 本周 daily：成功 6 次，失败 1 次"])

    def test_fallback_summary_goes_through_the_root_cleaning(self):
        root, _ = m.weekly_root("w", m.weekly_fallback_lines({
            "projects": [{"id": "al<pha>", "merged_prs": 1, "dependabot_merged": 0,
                          "excluded_merged": 0, "completed_issues": [], "median_hours_to_merge": None,
                          "ci": None, "errors": []}],
            "host": None, "daily_runs": None}), [], [m.WEEKLY_MODEL_FAILED], 10)
        self.assertIn("• al&lt;pha&gt;：合并 1 个 PR", root)
        self.assertEqual(root.split("\n")[-1], "周报生成失败（模型）")

    def test_fallback_summary_with_everything_missing(self):
        lines = m.weekly_fallback_lines({"projects": [], "host": None, "daily_runs": None})
        self.assertEqual(lines, ["• 主机：数据读取失败", "• 本周 daily：数据读取失败"])

    def test_weekly_stages_have_chinese_labels(self):
        self.assertEqual(m.failure("expire", "e", "/l"), "巡检失败（关闭过期提案）：e。日志：/l")
        self.assertEqual(m.stage_label("report"), "周报会话")
        self.assertEqual(m.stage_label("suggestions"), "周报建议")

    def test_a_failed_weekly_create_has_an_honest_line(self):
        item = m.Item("suggestion", "demo", fnd("k", "suggestion", title="T"),
                      issue_url=URL, issue_no=12, state="create-failed")
        self.assertEqual(m.weekly("w", [], [item]).split("\n"),
                         ["周报 w", "• 建议：T → 提案未建成，之后的周报可能再次建议"])

    def test_source_download_stage_label(self):
        self.assertEqual(m.stage_label("source"), "源码下载")
        self.assertEqual(line(m.Item("fetch_failed", "demo", stage="source")),
                         "• demo 数据读取失败：源码下载（详见日志）")

    def test_host_error_labels_are_chinese(self):
        self.assertEqual(m.host_error_label("disk:/data"), "磁盘 /data")
        self.assertEqual(m.host_error_label("state_dirs"), "状态目录")
        self.assertEqual(m.host_error_label("worktrees:beta"), "worktree beta")
        self.assertEqual(m.host_error_label("other"), "other")

    def test_model_failure_line(self):
        self.assertEqual(m.WEEKLY_MODEL_FAILED, "周报生成失败（模型）")


if __name__ == "__main__":
    unittest.main()
