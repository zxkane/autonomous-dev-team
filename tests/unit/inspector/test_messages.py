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
        texts = {"reviewed": "评审通过", "needs-decision": "评审未通过，需要你决定",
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
        self.assertEqual(m.rereview(12, "needs-decision"), "#12 复评：评审未通过，需要你决定")
        with self.assertRaises(ValueError):
            m.rereview(12, "create-retry")
        self.assertEqual(m.watchdog_stale(30, "12-10 09:00", "东京"),
                         "巡检已 30 小时没有成功运行（最后一次 12-10 09:00），请检查东京上的巡检 cron")
        self.assertEqual(m.watchdog_unreachable("timeout", "东京"), "读不到巡检状态（timeout），请检查东京")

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


if __name__ == "__main__":
    unittest.main()
