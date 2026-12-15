"""Review files for the inspector's draft-first issue flow.

The model session drafts under <workdir>/draft/, runs the llm-team panel
through team_review.py (which writes <workdir>/review/round-N/panel.json) and
records its own judgement in <workdir>/review/result.json. After the session,
verify() checks that those files are complete and consistent. It does not
defend against forgery: the session and the panel command run as the same
user, and what it guards against is a model's mistake. Every file the session
leaves is read with read_bounded, as a regular file of bounded size, so a
FIFO, a link or a huge file makes the review files unusable instead of
blocking or failing the job.
"""
import dataclasses
import hashlib
import json
import os
import re
import shutil
import stat
import string
from typing import Dict, List, Optional, Tuple

from inspector import github
from inspector.session import GH_HOST_NAMES

# The names the panel's environment never holds, whatever its caller's does:
# the GitHub tokens and the host settings (GH_HOST_NAMES).
PANEL_DROPPED_NAMES = ("GH_TOKEN", "GITHUB_TOKEN") + GH_HOST_NAMES
DRAFT_DIR = "draft"
TITLE_FILE = "title.txt"
BODY_FILE = "body.md"
UPDATE_COMMENT_FILE = "update-comment.md"
REVIEW_DIR = "review"
RESULT_FILE = "result.json"
PANEL_FILE = "panel.json"
MAX_ROUNDS = 3
MAX_TITLE = 256
MAX_BODY = 60000
POINT_MAX = 500
POINTS_PER_MEMBER = 10
COMMENT_MAX = 60000
EVIDENCE_MAX = 20000
# Byte limits of the files the session leaves. A draft file holds at most its
# character limit in UTF-8 (4 bytes a character) plus room for surrounding
# whitespace. Panel and result files, and the panel members' answers, are far
# smaller than REVIEW_FILE_MAX.
_FILE_SPACE = 4096
TITLE_FILE_MAX = 4 * MAX_TITLE + _FILE_SPACE
BODY_FILE_MAX = 4 * MAX_BODY + _FILE_SPACE
REVIEW_FILE_MAX = 1024 * 1024
# The heading of plan-eng-review's terminal report. The skill writes its review
# into the plan file unless it is given a report path; in the body it would be
# filed as the issue.
ENG_REPORT_HEADING = "## GSTACK REVIEW REPORT"

REVIEW_RE = re.compile(r"<!--\s*inspector-review:\s*round=(%s)\s+plan-eng-review=(pass|fail)\s+team=(pass|fail)\s*-->"
                       % "|".join(str(n) for n in range(1, MAX_ROUNDS + 1)))

PROMPT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts", "team-review.md")
ACTION_TEXT = {
    "create": "a draft for a new issue",
    "update": "a draft update to an existing issue",
    "rereview": "a draft revision of an existing issue after the owner's feedback",
}
_STRIP = " \t*_`"
# A verdict is a whole line of the member's own: a quoted one (">") is not.
# A BLOCKING line may be quoted; it only makes the panel stricter.
_VERDICT_RE = re.compile(r"^[ \t*_`#-]*VERDICT[ \t*_`]*[:：][ \t*_`]*(pass|fail)\b[ \t*_`.]*$", re.I | re.M)
_BLOCKING_RE = re.compile(r"^[ \t>*_`#-]*BLOCKING[ \t*_`]*[:：][ \t*_`]*(.+?)[ \t*_`]*$", re.I | re.M)
_NONE_POINTS = {"none", "n/a", "无"}
_NO_POINTS_PREFIX = "No BLOCKING line; the answer said: "
_ROUND_DIR_RE = re.compile(r"^round-(\d+)$")


class DraftError(ValueError):
    pass


class UnsafeFile(OSError):
    """A file the session left that is not a regular file, or is too long."""


def read_bounded(path: str, limit: int) -> bytes:
    """The bytes of the regular file at `path`, at most `limit` of them.

    The session leaves these files, so nothing about them is taken on trust:
    a symbolic link as the last path component is not followed, the open does
    not wait on a FIFO, and anything but a regular file is refused, as is a
    file longer than `limit`. Raises OSError (UnsafeFile for those two)."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise UnsafeFile("%s is not a regular file" % os.path.basename(path))
        chunks, size = [], 0
        while size <= limit:
            chunk = os.read(fd, limit + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        if size > limit:
            raise UnsafeFile("%s is longer than %d bytes" % (os.path.basename(path), limit))
        return b"".join(chunks)
    finally:
        os.close(fd)


def read_text(path: str, limit: int, errors: str = "strict") -> str:
    """read_bounded's bytes as UTF-8 text, with newlines translated as open() does."""
    text = read_bounded(path, limit).decode("utf-8", errors)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _load_json(path: str):
    """The JSON value of a panel or result file. Raises OSError or ValueError."""
    text = read_text(path, REVIEW_FILE_MAX)
    try:
        return json.loads(text)
    except RecursionError:
        raise ValueError("%s is nested too deeply" % os.path.basename(path)) from None


@dataclasses.dataclass(frozen=True)
class Draft:
    title: str
    body: str
    update_comment: Optional[str]


def _read_text(path: str, what: str, limit: int, *, optional: bool = False) -> Optional[str]:
    """The text of a draft file; None for an optional one that does not exist."""
    try:
        return read_text(path, limit)
    except UnsafeFile as exc:
        raise DraftError(str(exc))
    except (OSError, UnicodeDecodeError) as exc:
        if optional and isinstance(exc, FileNotFoundError):
            return None
        raise DraftError("%s is unreadable (%s)" % (what, type(exc).__name__))


def _checked_text(text: str, what: str) -> str:
    if not text.strip():
        raise DraftError("%s is empty" % what)
    if len(text.strip()) > MAX_BODY:
        raise DraftError("%s is longer than %d characters" % (what, MAX_BODY))
    return text


def read_draft(workdir: str) -> Draft:
    d = os.path.join(workdir, DRAFT_DIR)
    title = _read_text(os.path.join(d, TITLE_FILE), TITLE_FILE, TITLE_FILE_MAX).strip()
    if not title:
        raise DraftError("the title is empty")
    if "\n" in title or "\r" in title:
        raise DraftError("the title has more than one line")
    if len(title) > MAX_TITLE:
        raise DraftError("the title is longer than %d characters" % MAX_TITLE)
    body = _checked_text(_read_text(os.path.join(d, BODY_FILE), BODY_FILE, BODY_FILE_MAX),
                         BODY_FILE)
    if any(line.strip() == ENG_REPORT_HEADING for line in body.splitlines()):
        raise DraftError("%s holds plan-eng-review's report (%r): that report belongs in its "
                         "report file, %s/eng-review-<round>.md, not in the draft; take it out "
                         "of %s" % (BODY_FILE, ENG_REPORT_HEADING, REVIEW_DIR, BODY_FILE))
    update = _read_text(os.path.join(d, UPDATE_COMMENT_FILE), UPDATE_COMMENT_FILE,
                        BODY_FILE_MAX, optional=True)
    if update is not None:
        update = _checked_text(update, UPDATE_COMMENT_FILE)
    return Draft(title, body, update)


def draft_sha256(title: str, body: str) -> str:
    return hashlib.sha256((title.strip() + "\n" + body).encode("utf-8")).hexdigest()


@dataclasses.dataclass(frozen=True)
class MemberAnswer:
    verdict: str
    blocking: Tuple[str, ...]


def parse_answer(text: str) -> Optional[MemberAnswer]:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    verdicts = {m.group(1).lower() for m in _VERDICT_RE.finditer(text)}
    if not verdicts:
        return None
    # Verdict lines that disagree fail: a later line never outvotes the
    # member's own objection.
    verdict = verdicts.pop() if len(verdicts) == 1 else "fail"
    points: List[str] = []
    for m in _BLOCKING_RE.finditer(text):
        point = m.group(1).strip(_STRIP).strip()
        if not point or point.rstrip(" .。!").lower() in _NONE_POINTS:
            continue
        points.append(point[:POINT_MAX])
        if len(points) == POINTS_PER_MEMBER:
            break
    if verdict == "fail" and not points:
        # Fail closed: a failing answer without BLOCKING lines still blocks.
        said = " ".join(_VERDICT_RE.sub("", text).split())
        points.append((_NO_POINTS_PREFIX + said)[:POINT_MAX])
    return MemberAnswer(verdict, tuple(points))


@dataclasses.dataclass(frozen=True)
class Panel:
    round: int
    draft_sha256: str
    min_responders: int
    answers: Dict[str, MemberAnswer]
    missing: Tuple[str, ...]
    # llm-team's exit status; None for a panel file written without it
    exit_status: Optional[int] = None

    @property
    def responded(self) -> int:
        return len(self.answers)

    @property
    def available(self) -> bool:
        return self.responded >= self.min_responders


def collect_panel(out_dir: str, *, round_no: int, sha: str, min_responders: int) -> Panel:
    names = set()
    try:
        entries = os.listdir(out_dir)
    except OSError:
        entries = []
    for entry in entries:
        for ext in (".md", ".err"):
            if entry.endswith(ext):
                stem = entry[:-len(ext)]
                if stem and stem != "prompt" and not stem.startswith("."):
                    names.add(stem)
    answers: Dict[str, MemberAnswer] = {}
    for name in sorted(names):
        try:
            parsed = parse_answer(read_text(os.path.join(out_dir, name + ".md"),
                                            REVIEW_FILE_MAX, errors="replace"))
        except OSError:  # missing, not a regular file, or too long: no answer
            parsed = None
        if parsed is not None:
            answers[name] = parsed
    missing = tuple(sorted(n for n in names if n not in answers))
    return Panel(round_no, sha, min_responders, answers, missing)


def write_panel(path: str, panel: Panel) -> None:
    data = {"round": panel.round, "draft_sha256": panel.draft_sha256,
            "min_responders": panel.min_responders,
            "answers": {m: {"verdict": a.verdict, "blocking": list(a.blocking)}
                        for m, a in sorted(panel.answers.items())},
            "missing": list(panel.missing)}
    if panel.exit_status is not None:
        data["exit_status"] = panel.exit_status
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_str_list(v) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def read_panel(path: str) -> Panel:
    data = _load_json(path)
    required = {"round", "draft_sha256", "min_responders", "answers", "missing"}
    if not isinstance(data, dict) or not required <= set(data) <= required | {"exit_status"}:
        raise ValueError("panel file has the wrong keys")
    if not (_is_int(data["round"]) and isinstance(data["draft_sha256"], str)
            and _is_int(data["min_responders"]) and isinstance(data["answers"], dict)
            and _is_str_list(data["missing"])
            and (_is_int(data["exit_status"]) if "exit_status" in data else True)):
        raise ValueError("panel file has the wrong types")
    answers = {}
    for member, a in data["answers"].items():
        if (not isinstance(a, dict) or set(a) != {"verdict", "blocking"}
                or a["verdict"] not in ("pass", "fail") or not _is_str_list(a["blocking"])):
            raise ValueError("panel file has a bad answer")
        answers[member] = MemberAnswer(a["verdict"], tuple(a["blocking"]))
    return Panel(data["round"], data["draft_sha256"], data["min_responders"], answers,
                 tuple(data["missing"]), data.get("exit_status"))


@dataclasses.dataclass(frozen=True)
class PanelConfig:
    workdir: str
    llm_team: str
    team_config: str
    team: str
    timeout_seconds: int
    min_responders: int
    repo: str
    action: str


_CONFIG_TYPES = {"workdir": str, "llm_team": str, "team_config": str, "team": str,
                 "timeout_seconds": int, "min_responders": int, "repo": str, "action": str}


def write_panel_config(path: str, cfg: PanelConfig) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)
        json.dump(dataclasses.asdict(cfg), fh, indent=1)


def load_panel_config(path: str) -> PanelConfig:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict) or set(data) != set(_CONFIG_TYPES):
        raise ValueError("panel config has the wrong keys")
    for key, typ in _CONFIG_TYPES.items():
        v = data[key]
        if not isinstance(v, typ) or (typ is int and isinstance(v, bool)):
            raise ValueError("panel config key %s has the wrong type" % key)
    return PanelConfig(**data)


def round_dir(workdir: str, n: int) -> str:
    return os.path.join(workdir, REVIEW_DIR, "round-%d" % n)


# ---- evidence and prompt ----------------------------------------------------

def evidence_text(input_data: dict) -> str:
    try:
        return _evidence_text(input_data)
    except (TypeError, AttributeError, KeyError) as exc:
        raise ValueError("input.json has fields of the wrong type (%s)" % type(exc).__name__)


def _evidence_text(input_data: dict) -> str:
    for key in ("findings", "dependabot_prs"):
        if not isinstance(input_data.get(key) or [], list):
            raise TypeError(key)
    parts = []
    for f in input_data.get("findings") or []:
        part = "Finding: %s\nkey: %s\ntitle: %s\nseverity: %s\nids: %s\nurl: %s\ndetail: %s" % (
            f.get("kind", ""), f.get("key", ""), f.get("title", ""), f.get("severity", ""),
            ", ".join(str(i) for i in f.get("ids") or []), f.get("url", ""), f.get("detail", ""))
        # A CI finding's failed run: the panel sees the excerpt, never the
        # session's log file or its path.
        excerpt = f.get("log_excerpt")
        if excerpt is not None:
            if not isinstance(excerpt, str):
                raise TypeError("log_excerpt")
            part += ("\nlog excerpt (the failed run's error lines; the drafting session had "
                     "the whole log):\n" + excerpt)
        parts.append(part)
    prs = input_data.get("dependabot_prs") or []
    if prs:
        parts.append("Dependabot pull requests:\n" + "\n".join(
            "#%s %s %s" % (p.get("number", ""), p.get("title", ""), p.get("url", "")) for p in prs))
    text = "\n\n".join(parts)
    if len(text) > EVIDENCE_MAX:
        note = "\n(evidence cut)"
        text = text[:EVIDENCE_MAX - len(note)] + note
    return text


def panel_prompt(*, repo: str, action: str, evidence: str, title: str, body: str, nonce: str) -> str:
    with open(PROMPT_FILE, encoding="utf-8") as fh:
        template = string.Template(fh.read())
    return template.substitute(repo=repo, action_text=ACTION_TEXT.get(action, ACTION_TEXT["create"]),
                               evidence=evidence, title=title, body=body, nonce=nonce)


# ---- running the panel ------------------------------------------------------

def _members(panel: Panel) -> List[str]:
    return sorted(set(panel.answers) | set(panel.missing))


def summary_text(panel: Panel) -> str:
    total = panel.responded + len(panel.missing)
    # the prompt tells the session to stop at "PANEL: unavailable"
    exited = ""
    if not panel.responded and panel.exit_status not in (None, 0):
        exited = "; llm-team exited %d" % panel.exit_status
    lines = ["PANEL: %s (%d of %d answered, %d needed%s)" % (
        "available" if panel.available else "unavailable", panel.responded, total,
        panel.min_responders, exited)]
    for member in _members(panel):
        a = panel.answers.get(member)
        if a is None:
            lines.append("[%s] no answer" % member)
            continue
        lines.append("[%s] verdict: %s" % (member, a.verdict))
        for i, point in enumerate(a.blocking, 1):
            lines.append("[%s #%d] %s" % (member, i, point))
    return "\n".join(lines)


def run_panel(runner, cfg: PanelConfig, round_no: int, *, nonce: str) -> Panel:
    draft = read_draft(cfg.workdir)
    try:
        with open(os.path.join(cfg.workdir, "input.json"), encoding="utf-8") as fh:
            input_data = json.load(fh)
        if not isinstance(input_data, dict):
            raise ValueError("not an object")
    except (OSError, ValueError) as exc:
        raise DraftError("input.json is unreadable (%s)" % type(exc).__name__)
    sha = draft_sha256(draft.title, draft.body)
    rd = round_dir(cfg.workdir, round_no)
    shutil.rmtree(rd, ignore_errors=True)
    out_dir = os.path.join(rd, "panel")
    os.makedirs(out_dir, mode=0o700)
    os.chmod(rd, 0o700)
    os.chmod(out_dir, 0o700)
    prompt_path = os.path.join(rd, "prompt.md")
    with open(prompt_path, "w", encoding="utf-8") as fh:
        fh.write(panel_prompt(repo=cfg.repo, action=cfg.action, evidence=evidence_text(input_data),
                              title=draft.title, body=draft.body, nonce=nonce))
    env = {k: v for k, v in os.environ.items() if k not in PANEL_DROPPED_NAMES}
    result = runner.run(["bash", cfg.llm_team, "--prompt", prompt_path, "--out", out_dir,
                         "--mode", cfg.team, "--config", cfg.team_config], timeout=cfg.timeout_seconds, env=env)
    with open(os.path.join(rd, "llm-team.log"), "w", encoding="utf-8") as fh:
        fh.write("exit %d\n--- stdout ---\n%s\n--- stderr ---\n%s\n"
                 % (result.returncode, result.stdout, result.stderr))
    if result.returncode == 2:
        panel = Panel(round_no, sha, cfg.min_responders, {}, ())
    else:
        panel = collect_panel(out_dir, round_no=round_no, sha=sha, min_responders=cfg.min_responders)
    panel = dataclasses.replace(panel, exit_status=result.returncode)
    write_panel(os.path.join(rd, PANEL_FILE), panel)
    return panel


# ---- verification -----------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class Point:
    member: str
    index: int
    text: str
    confirmed: bool
    why: str


@dataclasses.dataclass(frozen=True)
class Round:
    number: int
    eng_pass: bool
    eng_points: Tuple[str, ...]
    points: Tuple[Point, ...]
    panel: Panel

    @property
    def confirmed_points(self) -> Tuple[Point, ...]:
        return tuple(p for p in self.points if p.confirmed)

    @property
    def team_pass(self) -> bool:
        return not self.confirmed_points

    @property
    def passed(self) -> bool:
        return self.eng_pass and self.team_pass


@dataclasses.dataclass(frozen=True)
class Verdict:
    outcome: str
    reason: Optional[str]
    draft: Optional[Draft]
    rounds: Tuple[Round, ...]
    detail: str = ""  # why the draft was refused (reason "draft"): the DraftError text


def _load_result(path: str) -> Optional[list]:
    """The validated `rounds` list of result.json, or None when it is unusable."""
    try:
        data = _load_json(path)
    except (OSError, ValueError):
        return None
    rounds = data.get("rounds") if isinstance(data, dict) else None
    if not isinstance(rounds, list) or not 1 <= len(rounds) <= MAX_ROUNDS:
        return None
    for expected, r in enumerate(rounds, 1):
        if not isinstance(r, dict) or r.get("round") != expected or not _is_int(r.get("round")):
            return None
        eng, team = r.get("eng"), r.get("team")
        if (not isinstance(eng, dict) or eng.get("verdict") not in ("pass", "fail")
                or not _is_str_list(eng.get("points")) or not isinstance(team, list)):
            return None
        for t in team:
            if (not isinstance(t, dict) or not isinstance(t.get("member"), str)
                    or not _is_int(t.get("index")) or not isinstance(t.get("confirmed"), bool)
                    or not isinstance(t.get("why", ""), str)):
                return None
    return rounds


def _later_panel_on_disk(workdir: str, listed: int) -> bool:
    try:
        entries = os.listdir(os.path.join(workdir, REVIEW_DIR))
    except OSError:
        return False
    for entry in entries:
        m = _ROUND_DIR_RE.match(entry)
        if (m and int(m.group(1)) > listed
                and os.path.exists(os.path.join(workdir, REVIEW_DIR, entry, PANEL_FILE))):
            return True
    return False


def _build_round(entry: dict, panel: Panel) -> Round:
    adjudged: Dict[Tuple[str, int], Tuple[bool, str]] = {}
    for t in entry["team"]:
        why = t.get("why", "").strip()[:POINT_MAX]
        # A point is dropped only with a stated reason; anything else stands.
        confirmed = t["confirmed"] or not why
        key = (t["member"], t["index"])
        if key in adjudged and adjudged[key][0]:
            continue
        adjudged[key] = (confirmed, why)
    points = []
    for member in sorted(panel.answers):
        for i, text in enumerate(panel.answers[member].blocking, 1):
            confirmed, why = adjudged.get((member, i), (True, ""))
            points.append(Point(member, i, text, confirmed, why))
    eng = entry["eng"]
    return Round(entry["round"], eng["verdict"] == "pass",
                 tuple(p[:POINT_MAX] for p in eng["points"][:POINTS_PER_MEMBER]),
                 tuple(points), panel)


def verify(workdir: str, *, min_responders: int) -> Verdict:
    try:
        draft = read_draft(workdir)
    except DraftError as exc:
        return Verdict("invalid", "draft", None, (), str(exc))
    entries = _load_result(os.path.join(workdir, REVIEW_DIR, RESULT_FILE))
    if entries is None or _later_panel_on_disk(workdir, len(entries)):
        return Verdict("invalid", "result", draft, ())
    rounds: List[Round] = []
    for entry in entries:
        path = os.path.join(round_dir(workdir, entry["round"]), PANEL_FILE)
        try:
            panel = read_panel(path)
        except (OSError, ValueError):
            return Verdict("invalid", "panel", draft, tuple(rounds))
        if panel.round != entry["round"]:
            return Verdict("invalid", "panel", draft, tuple(rounds))
        rounds.append(_build_round(entry, panel))
    if any(r.panel.responded < min_responders for r in rounds[:-1]):
        # Every round needs the quorum. The session stops after an
        # unavailable panel, so a later round cannot make up for it.
        return Verdict("invalid", "panel", draft, tuple(rounds))
    last = rounds[-1]
    if last.panel.responded < min_responders:
        return Verdict("unavailable", "panel", draft, tuple(rounds))
    if last.panel.draft_sha256 != draft_sha256(draft.title, draft.body):
        return Verdict("invalid", "changed", draft, tuple(rounds))
    return Verdict("pass" if last.passed else "fail", None, draft, tuple(rounds))


# ---- text for GitHub --------------------------------------------------------

def marker(rnd: Round) -> str:
    return "<!-- inspector-review: round=%d plan-eng-review=%s team=%s -->" % (
        rnd.number, "pass" if rnd.eng_pass else "fail", "pass" if rnd.team_pass else "fail")


def comment_body(rnd: Round, total: int) -> str:
    panel = rnd.panel
    head = ["Review round %d of %d: plan-eng-review %s, team review %s." % (
        rnd.number, total, "pass" if rnd.eng_pass else "fail", "pass" if rnd.team_pass else "fail"),
        "", "plan-eng-review:"]
    head += ["- %s" % p for p in rnd.eng_points] or ["- no blocking points"]
    members = len(panel.answers) + len(panel.missing)
    verdicts = ", ".join("%s %s" % (m, panel.answers[m].verdict) for m in sorted(panel.answers))
    team = "Team review: %d of %d members answered" % (panel.responded, members)
    head += ["", team + (" (%s)." % verdicts if verdicts else ".")]
    items = []
    for p in rnd.points:
        status = "Confirmed." if p.confirmed else "Not confirmed: %s" % p.why
        items.append("- [%s #%d] %s\n  %s" % (p.member, p.index, p.text, status))
    note_room = 80
    text = "\n".join(head + items)
    shown = len(items)
    while shown > 0 and len(text) > COMMENT_MAX - note_room:
        shown -= 1
        text = "\n".join(head + items[:shown])
    if shown < len(items):
        text += "\n(… %d more points not shown)" % (len(items) - shown)
    return text[:COMMENT_MAX]


def key_line(key: str) -> str:
    return "<!-- inspector-key: %s -->" % key


def _drop_marker(match) -> str:
    """A key marker goes; one with no key is no marker and stays."""
    return "" if match.group(1).strip(" \t") else match.group(0)


def strip_key(body: str) -> str:
    """`body` without its key markers (github.marker_keys reads them). Each marker goes
    from its line, and the line goes too, with its line ending, only when
    nothing but spaces and tabs is left: any other text on it, before or
    after the marker, stays in place, such as the owner's heading."""
    out = []
    for line in body.splitlines(keepends=True):
        text = line.splitlines()[0]
        kept = github.MARKER_RE.sub(_drop_marker, text)
        if kept == text:
            out.append(line)
        elif kept.strip(" \t"):
            out.append(kept + line[len(text):])
    return "".join(out)
