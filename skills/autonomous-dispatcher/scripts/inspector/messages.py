"""Slack message templates (Chinese). Every dynamic value goes through clean()."""
import dataclasses
import datetime
import re
import zoneinfo
from typing import List, Optional, Sequence, Tuple

from .model import Finding

FOOTER = "回 OK 加 autonomous，回 不做 关闭；有多个提案时写编号，如「做 #12」"
REVIEW_TEXT = {
    "reviewed": "评审通过",
    "pending": "评审未完成，明天重试",
    "review-stuck": "两次没评审完，需要你看日志",
    "unchanged": "没过评审，issue 没改，要点见线程",
    "closed": "没有通过的评审记录，已关闭，之后重新提案",
    # a weekly suggestion: the daily job does not propose it again; a later
    # weekly report may suggest it again, through review
    "closed-suggestion": "没有通过的评审记录，已关闭；日巡检不会重提周建议，之后的周报可能经评审再提；"
                         "现在要做的话重新打开它，把 proposal 标签换成 autonomous",
    # another open issue carries the same key
    "closed-duplicate": "没有通过的评审记录，同一发现另有 issue，已按重复关闭",
}
NOT_WRITTEN = {
    "review": "卡在 %(stage)s；证据不变时 %(retry)s 再试",
    "review-cve": "卡在 %(stage)s；证据不变时 %(retry)s 再试，出现新的 advisory 会提前",
    "review-edit": "卡在 %(stage)s；正文再改过之后会重新评审，否则 %(retry)s 再试",
    "unavailable": "评审面板只有 %(responded)d 个成员回复（至少要 %(needed)d 个）",
    "unavailable-exit": "评审面板只有 %(responded)d 个成员回复（至少要 %(needed)d 个），"
                        "llm-team 退出码 %(status)d",
    "invalid": "会话没有留下完整的评审结果",
    "check": "内容检查没过（可能含私有项目名或凭据），没有写入",
    "key": "发现的键含不能写进 issue 的字符，没有写入",
    "owner-feedback": "草稿新加或改动了 Owner feedback 段，没有写入",
    "github": "写入 GitHub 失败",
    "changed": "评审期间 issue 被改过，没有写回",
    "advisories": "草稿没有写进全部新的 advisory",
}
TITLE_MAX = 60
POINT_MAX = 300
POINTS_MAX = 8
# Stage codes that the jobs pass in fetch_failed items and failure lines.
STAGE_LABELS = {
    "ci": "CI 运行记录", "issues": "issue 列表", "dispatcher": "调度器", "osv": "CVE 扫描",
    "proposals": "提案", "rereview": "复评",
    "start": "启动", "token": "读取 Slack token", "state": "读取状态", "collect": "采集",
    "reconcile": "比对", "post": "发消息", "save": "保存",
    # the weekly report's collection stages
    "merged_prs": "合并的 PR", "issues_since": "issue 活动", "labels": "标签历史",
    "comments": "评论", "metrics": "指标文件", "dependabot": "Dependabot",
    "source": "源码下载", "expire": "关闭过期提案", "report": "周报会话", "suggestions": "周报建议",
}
WEEKLY_MODEL_FAILED = "周报生成失败（模型）"
DETAILS_MAX = 8000
DETAILS_CUT = "（细节过长，已截断）"
DAILY_ORDER =("stalled", "idle", "dispatcher", "ci", "cve", "cve_held", "fetch_failed")
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


@dataclasses.dataclass(frozen=True)
class Item:
    kind: str
    project: str
    finding: Optional[Finding] = None
    issue_url: Optional[str] = None
    issue_no: Optional[int] = None
    state: Optional[str] = None
    stage: Optional[str] = None
    note: Optional[str] = None


def _plain(text) -> str:
    return " ".join(_COMMENT.sub("", str(text)).split())


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def clean(text) -> str:
    return _escape(_plain(text))


def _plain_cut(text, limit: int) -> str:
    """_plain(), cut to `limit` visible characters; a cut adds an ellipsis."""
    plain = _plain(text)
    if len(plain) <= limit:
        return plain
    return plain[:limit].rstrip() + "…"


def _clean_cut(text, limit: int) -> str:
    """clean(), after cutting the visible text to `limit` characters (so an
    escape such as &amp; is never split); a cut adds an ellipsis."""
    return _escape(_plain_cut(text, limit))


def _link(url, text: str) -> str:
    """text is already cleaned; the URL is linked only when it is safe."""
    if (url and url.startswith("https://")
            and not re.search(r"[\s<>|]", url)):
        return "<%s|%s>" % (url.replace("&", "&amp;"), text)
    return text


def _proposal(item: Item) -> Tuple[str, bool]:
    """Returns (suffix, has_proposal_link)."""
    state = item.state
    if state == "create-retry":
        return " → 提案未建成，明天重试", False
    if state == "create-stuck":
        return " → 提案两次没建成，需要你看日志", False
    if state == "create-failed":
        return " → 提案未建成，之后的周报可能再次建议", False
    if state == "update-retry":
        return " → 提案未更新，明天重试", False
    if state == "update-stuck":
        return " → 提案两次没更新成，需要你看日志", False
    if state == "deferred":
        return " → 今天已达新建上限，没有建提案", False
    if state == "review-failed":
        if not item.note:
            raise ValueError("review-failed item needs a note")
        return " → 没建：%s，要点见线程" % clean(item.note), False
    if state is not None and state not in REVIEW_TEXT:
        raise ValueError("unknown proposal state: %r" % state)
    if not item.issue_url:
        return "", False
    num = "#%s" % clean(item.issue_no)
    linked = _link(item.issue_url, num)
    suffix = " → 提案 %s" % linked
    if state:
        suffix += "（%s）" % REVIEW_TEXT[state]
    return suffix, linked != num


def stage_label(code: str) -> str:
    """The Chinese label of a stage code; an unknown code renders as itself."""
    return STAGE_LABELS.get(code, code)


def _key_parts(finding: Finding) -> dict:
    """The one place that reads the pinned key formats (see model.Finding)."""
    key = finding.key
    kind = key.split(":", 1)[0]
    if kind in ("stalled", "idle"):
        tail = key.split("#", 1)[1]
        number, _, label = tail.partition(":")
        return {"n": number, "label": label}
    if kind == "ci":
        return {"workflow": key.split(":", 2)[2]}
    if kind == "dispatcher":
        return {"check": key.rsplit(":", 1)[1]}
    return {}


def _need(item: Item) -> Finding:
    if item.finding is None:
        raise ValueError("%s item needs a finding" % item.kind)
    return item.finding


def _line(item: Item) -> Tuple[str, bool]:
    p = clean(item.project)
    kind = item.kind
    if kind in ("stalled", "idle"):
        f = _need(item)
        parts = _key_parts(f)
        reason = clean(f.detail)
        why = "：" + reason if reason else ""
        if kind == "stalled":
            return "• %s #%s 已停（stalled）%s → 回「重试 #%s」" % (
                p, parts["n"], why, parts["n"]), False
        return "• %s #%s 在 %s 已 %s 小时没有动静%s" % (
            p, parts["n"], clean(parts["label"]), clean(f.hours), why), False
    if kind == "dispatcher":
        f = _need(item)
        check = _key_parts(f)["check"]
        detail = clean(f.detail)
        if check == "cron_missing":
            body = "crontab 里没有调度行"
        elif check == "tick_stale":
            body = {"missing": "找不到 tick 日志",
                    "no-complete": "tick 日志里没有完成记录"}.get(
                        detail, "%s 分钟没有完成一轮 tick" % detail)
        elif check == "tick_error":
            body = "最近一轮 tick 报错：%s" % detail
        else:
            raise ValueError("unknown dispatcher check: %r" % check)
        return "• %s 调度器：%s" % (p, body), False
    if kind == "ci":
        f = _need(item)
        suffix, linked = _proposal(item)
        run = _link(f.url, "运行记录")
        return "• %s main 上「%s」失败（%s）%s" % (
            p, clean(_key_parts(f)["workflow"]), run, suffix), linked
    if kind == "fetch_failed":
        return "• %s 数据读取失败：%s（详见日志）" % (p, clean(stage_label(item.stage or ""))), False
    if kind == "suggestion":
        suffix, linked = _proposal(item)
        return "• 建议：%s%s" % (clean(_need(item).title), suffix), linked
    if kind == "suggestion_config":
        return "• 建议（只改本机配置）：%s" % clean(_need(item).title), False
    raise ValueError("unknown item kind: %r" % kind)


def _daily_lines(items: List[Item]) -> List[Tuple[str, bool]]:
    out = []
    for kind in DAILY_ORDER:
        group = [i for i in items if i.kind == kind]
        if kind in ("cve", "cve_held"):
            by_project = {}
            for i in group:
                by_project.setdefault(i.project, []).append(i)
            for project, members in by_project.items():
                p, k = clean(project), len(members)
                if kind == "cve":
                    # Linked from any linked member: a batch proposal may leave
                    # an advisory to the next update, unlinked until then.
                    head = next((i for i in members if i.issue_url), members[0])
                    suffix, linked = _proposal(head)
                    out.append(("• %s 依赖有 %d 个高危/严重漏洞%s" % (p, k, suffix), linked))
                else:
                    m = clean(members[0].issue_no)
                    out.append(("• %s 又发现 %d 个高危/严重漏洞，等 #%s 关闭后再提" % (p, k, m), False))
        else:
            out.extend(_line(i) for i in group)
    unknown = {i.kind for i in items} - set(DAILY_ORDER)
    if unknown:
        raise ValueError("unknown item kind: %r" % sorted(unknown)[0])
    return out


def cap_note(deferred: int, cap: int) -> str:
    return "• 另有 %d 个提案今天已达上限（%d 个），明天继续" % (deferred, cap)


def daily(date_label: str, items: List[Item], cap_note: Optional[str],
          limit_lines: int) -> Tuple[Optional[str], Optional[str]]:
    lines = _daily_lines(items)
    if not lines and not cap_note:
        return None, None
    header = "巡检 %s：%d 项新发现" % (clean(date_label), len(lines))

    def build(k: int) -> List[str]:
        shown = lines[:k]
        out = [header] + [t for t, _ in shown]
        if k < len(lines):
            out.append("另有 %d 项，见线程" % (len(lines) - k))
        if cap_note:
            out.append(cap_note)
        if any(link for _, link in shown):
            out.append(FOOTER)
        return out

    k = len(lines)
    while k > 0 and len(build(k)) > limit_lines:
        k -= 1
    root = "\n".join(build(k))
    if k == len(lines):
        return root, None
    rest = lines[k:]
    over = [t for t, _ in rest]
    if any(link for _, link in rest):
        over.append(FOOTER)
    return root, "\n".join(over)


def _tz_time(when: datetime.datetime, tz: str) -> datetime.datetime:
    if when.tzinfo is None:
        raise ValueError("naive datetime")
    return when.astimezone(zoneinfo.ZoneInfo(tz))


def date_label(when: datetime.datetime, tz: str) -> str:
    return _tz_time(when, tz).strftime("%m-%d")


def time_label(when: datetime.datetime, tz: str) -> str:
    return _tz_time(when, tz).strftime("%m-%d %H:%M")


def failure(stage: str, error: str, log_path: str) -> str:
    return "巡检失败（%s）：%s。日志：%s" % (
        clean(stage_label(stage)), clean(error), clean(log_path))


def sessions_stopped(code: str) -> str:
    return "提案会话没有运行：%s" % clean(code)


def rereview(issue_no: int, state: str) -> str:
    if state not in REVIEW_TEXT:
        raise ValueError("unknown review state: %r" % state)
    return "#%s 复评：%s" % (clean(issue_no), REVIEW_TEXT[state])


def stage_text(eng_failed: bool, team_failed: bool) -> str:
    names = [n for n, failed in (("plan-eng-review", eng_failed), ("team review", team_failed))
             if failed]
    return " 和 ".join(names)


def stuck_at(title: str, stage: str) -> str:
    """An Item's note: raw text, like every Item field, with the title cut to
    TITLE_MAX visible characters. _proposal escapes it once when it renders
    the line."""
    return "「%s」卡在 %s" % (_plain_cut(title, TITLE_MAX), _plain(stage))


def review_note(title: str, *, created: bool, code: str, points: Sequence[str] = (),
                **values) -> str:
    """The thread text for a draft that was not written: one line with the
    reason, then up to POINTS_MAX review points. The title and the points are
    cleaned here; `values` fill the reason as they are, so they must be
    program text (counts, stage names, dates), never text a model wrote."""
    reason = NOT_WRITTEN[code] % values
    lines = ["「%s」%s：%s" % (_clean_cut(title, TITLE_MAX), "没建" if created else "没改", reason)]
    lines += ["• " + _clean_cut(p, POINT_MAX) for p in points[:POINTS_MAX]]
    if len(points) > POINTS_MAX:
        lines.append("（另有 %d 条）" % (len(points) - POINTS_MAX))
    return "\n".join(lines)


def watchdog_stale(hours, last_time: str, label: str) -> str:
    return "巡检已 %s 小时没有成功运行（最后一次 %s），请检查%s上的巡检 cron" % (
        clean(hours), clean(last_time), clean(label))


def watchdog_missing(label: str) -> str:
    return "找不到巡检的成功记录，请检查%s上的巡检 cron" % clean(label)


def watchdog_unreachable(error: str, label: str) -> str:
    return "读不到巡检状态（%s），请检查%s" % (clean(error), clean(label))


def watchdog_future(last_time: str, label: str) -> str:
    return "巡检的最后成功时间（%s）在未来，两台主机的时钟可能不一致，请检查%s和看门狗所在主机的时钟" % (
        clean(last_time), clean(label))


def range_label(start: datetime.datetime, end: datetime.datetime, tz: str) -> str:
    return "%s ~ %s" % (date_label(start, tz), date_label(end, tz))


def _weekly_frame(range_label: str, suggestions: List[Item]) -> Tuple[str, List[str]]:
    """The header and the lines that close the root: suggestions, then the footer."""
    rendered = [_line(i) for i in suggestions]
    tail = [t for t, _ in rendered]
    if any(link for _, link in rendered):
        tail.append(FOOTER)
    return "周报 %s" % clean(range_label), tail


def weekly(range_label: str, summary_lines: List[str], suggestions: List[Item]) -> str:
    header, tail = _weekly_frame(range_label, suggestions)
    return "\n".join([header] + [clean(s) for s in summary_lines] + tail)


def weekly_root(range_label: str, summary_lines: List[str], suggestions: List[Item],
                extra: List[str], limit_lines: int) -> Tuple[str, List[str]]:
    """The root message within `limit_lines`: header, summary, suggestions,
    footer, then the finished `extra` lines. Summary lines that do not fit are
    returned (as given) for the head of the details reply."""
    header, tail = _weekly_frame(range_label, suggestions)
    room = max(0, limit_lines - 1 - len(tail) - len(extra))
    kept = [clean(s) for s in summary_lines[:room]]
    return "\n".join([header] + kept + tail + list(extra)), list(summary_lines[room:])


def weekly_details(moved: List[str], details: List[str]) -> Optional[str]:
    """The details reply: moved summary lines, then the details; every line
    cleaned, empty ones dropped, at most DETAILS_MAX characters in all."""
    lines = [c for c in (clean(x) for x in list(moved) + list(details)) if c]
    if not lines:
        return None
    text = "\n".join(lines)
    if len(text) <= DETAILS_MAX:
        return text
    budget = DETAILS_MAX - len(DETAILS_CUT) - 1
    kept, used = [], 0
    for line in lines:
        add = len(line) + (1 if kept else 0)
        if used + add > budget:
            break
        kept.append(line)
        used += add
    if not kept:
        kept = [lines[0][:budget]]
    return "\n".join(kept + [DETAILS_CUT])


def host_error_label(code: str) -> str:
    """A Chinese label for a host read error (`disk:<path>`, `state_dirs`,
    `worktrees:<project>`); an unknown code stays as it is."""
    if code.startswith("disk:"):
        return "磁盘 " + code[len("disk:"):]
    if code == "state_dirs":
        return "状态目录"
    if code.startswith("worktrees:"):
        return "worktree " + code[len("worktrees:"):]
    return code


def weekly_fallback_lines(metrics: dict) -> List[str]:
    """The summary when the model produced no report: plain numbers from
    metrics.json. The lines are raw text; weekly_root cleans them."""
    lines = []
    for p in metrics.get("projects") or []:
        parts = []
        if p.get("merged_prs") is not None:
            text = "合并 %d 个 PR" % p["merged_prs"]
            if p.get("dependabot_merged"):
                text += "（另有 Dependabot %d 个）" % p["dependabot_merged"]
            parts.append(text)
        if p.get("completed_issues") is not None:
            parts.append("完成 %d 个流水线 issue" % len(p["completed_issues"]))
        if p.get("median_hours_to_merge") is not None:
            parts.append("加 autonomous 到合并中位 %s 小时" % p["median_hours_to_merge"])
        if p.get("ci") is not None:
            parts.append("main CI 失败 %d/%d" % (p["ci"]["failed"], p["ci"]["runs"]))
        line = "• %s：%s" % (p["id"], "，".join(parts))
        errors = p.get("errors") or []
        if errors:
            line += ("；" if parts else "") + "数据读取失败：" + "、".join(
                stage_label(e) for e in errors)
        elif not parts:
            line += "没有数据"
        lines.append(line)
    host, parts = metrics.get("host"), []
    if host:
        disks = [d for d in host.get("disks") or [] if d.get("used_pct") is not None]
        if disks:
            parts.append("磁盘 " + "、".join("%s %g%%" % (d["path"], d["used_pct"]) for d in disks))
        if host.get("state_dirs") is not None:
            parts.append("状态目录 %d 个" % host["state_dirs"])
        trees = [w for w in host.get("worktrees") or [] if w.get("linked") is not None]
        if trees:
            parts.append("worktree " + "、".join(
                "%s %d 个%s" % (w["project"], w["linked"],
                               "（可清理 %d）" % w["prunable"] if w.get("prunable") else "")
                for w in trees))
        if host.get("errors"):
            parts.append("读取失败：" + "、".join(host_error_label(e) for e in host["errors"]))
    lines.append("• 主机：" + ("；".join(parts) if parts else "数据读取失败"))
    runs = metrics.get("daily_runs")
    lines.append("• 本周 daily：" + ("成功 %d 次，失败 %d 次" % (runs["ok"], runs["failed"])
                                 if runs else "数据读取失败"))
    return lines
