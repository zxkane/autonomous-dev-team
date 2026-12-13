"""The proposal session flow that the daily and the weekly job share.

One action is one model session, and the session only drafts and reviews:
it gets a read-only App token, a guard that allows no GitHub write, and the
commands that run the team review. It leaves the draft, each round's panel
and its own rulings in its work directory. After the session the flow checks
those files (review.verify). Only a draft that passed is written, and the
program writes it: check_post on every text, then, as the App with a write
token minted for this, the issue itself and each round's review comment;
the host's own gh swaps the label. A draft that did not pass writes nothing
to GitHub: the flow records why and leaves a note for the run's Slack thread.

The flow also keeps the order that protects private source (private repos
first, then a purge before the first public session), so the two jobs
cannot drift apart on those rules.
"""
import dataclasses
import datetime
import html
import json
import logging
import os
import re
import shlex
import shutil
import tempfile
import unicodedata
from typing import Dict, List, Optional, Sequence, Set, Tuple

from . import guard, messages, osv, proposals, review, session, slack
from .github import MARKER_RE, GhError, GitHub
from .jobs import error_text, write_json
from .messages import Item
from .model import Finding
from .proposals import issue_number
from .runner import Deps
from .state import State, local_day

logger = logging.getLogger("inspector.proposal_flow")

PROPOSAL_LABELS = ["proposal"]  # the labels of a new proposal
# R5 states that have no proposal to link
NO_LINK_CODES = ("create-retry", "create-stuck", "create-failed", "update-retry",
                 "update-stuck", "deferred", "review-failed")
TEAM_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "team_review.py")
# GitHub gives an issue's lastEditedAt in whole seconds, so a failed review of
# an issue is stamped this much before the clock reading taken just before
# the issue was read: an edit made after the read, in that same second, is
# still newer than the failure (review_waiting).
EDIT_TIME_STEP = datetime.timedelta(seconds=1)


def review_commands(panel_cfg_path: str) -> Tuple[str, str]:
    """The shell commands that run round 1 and round 2 of the team review."""
    one, two = ("python3 -I %s %s %d" % (shlex.quote(TEAM_SCRIPT), shlex.quote(panel_cfg_path), n)
                for n in (1, 2))
    return one, two


def inside(path: str, directory: str) -> bool:
    path, directory = os.path.realpath(path), os.path.realpath(directory)
    return path == directory or path.startswith(directory.rstrip(os.sep) + os.sep)


def make_item(finding: Finding, ref: Optional[str], code: Optional[str],
              note: Optional[str] = None) -> Optional[Item]:
    """The Slack item for one finding, or None when it cannot be rendered
    faithfully (R17: no idle item without hours, no link without a number).
    `ref` is the "owner/repo#N" of its proposal, `code` the R5 state and
    `note` what the line says about a draft that was not filed."""
    kind = finding.kind
    if kind == "idle" and finding.hours is None:
        return None
    if kind not in ("ci", "cve", "suggestion"):
        return Item(kind, finding.project, finding)
    number = issue_number(ref)
    if number is None or code in NO_LINK_CODES:
        return Item(kind, finding.project, finding, state=code, note=note)
    return Item(kind, finding.project, finding,
                issue_url="https://github.com/%s/issues/%d" % (finding.repo, number),
                issue_no=number, state=code, note=note)


class RunWide(Exception):
    """A session failure that every later session would repeat."""


@dataclasses.dataclass
class Outcome:
    states: Dict[str, str] = dataclasses.field(default_factory=dict)  # action key -> R5 code
    acted: List[Finding] = dataclasses.field(default_factory=list)
    created_refs: List[str] = dataclasses.field(default_factory=list)
    rereviews: List[Tuple[str, int, str]] = dataclasses.field(default_factory=list)
    held: Set[str] = dataclasses.field(default_factory=set)  # finding keys
    deferred_actions: int = 0
    stuck: List[str] = dataclasses.field(default_factory=list)
    failed: List[Item] = dataclasses.field(default_factory=list)
    session_error: Optional[str] = None
    updated: int = 0
    sessions: int = 0
    # action key -> what the root line says about a draft that was not filed
    root_notes: Dict[str, str] = dataclasses.field(default_factory=dict)
    # (issue ref, or None for a new issue; text) per draft that was not written.
    # The text is messages.review_note's, already escaped for Slack: post it as it is.
    thread_notes: List[Tuple[Optional[str], str]] = dataclasses.field(default_factory=list)


def _bounded(name: str) -> str:
    # Only an ASCII letter or digit next to the name blocks a match, so the name
    # is found at the end of a sentence, inside a hyphen compound or a slug, and
    # next to Chinese text (\w would match Chinese characters).
    return r"(?<![A-Za-z0-9])" + re.escape(name) + r"(?![A-Za-z0-9])"


def private_patterns(cfg) -> List[str]:
    """cfg.deny_patterns plus, for every non-public project and a non-public
    pipeline repo, its owner/name, its bounded name and (projects) its bounded
    id. The guard applies them to writes to public repos only."""
    out = list(cfg.deny_patterns)
    named = [(p.repo, p.id) for p in cfg.projects if not p.public]
    pipeline = cfg.pipeline_repo
    if pipeline.repo and not pipeline.public:
        named.append((pipeline.repo, ""))
    for repo, ident in named:
        for pattern in (re.escape(repo), _bounded(repo.split("/")[-1]),
                        _bounded(ident) if ident else ""):
            if pattern and pattern not in out:
                out.append(pattern)
    return out


def key_refusal(key: str, *, repo: str, public: bool, deny_patterns: List[str],
                secrets: Sequence[str] = ()) -> Optional[Tuple[str, str]]:
    """Why `key` must not go into an issue's key line, as (note code,
    reason), or None.

    A key is made from outside data (a CI key holds the workflow's name), and
    the program adds the key line after the draft's texts were checked. So
    the key gets the checks of every posted text (check_post, code "check":
    private details in a public repo, tokens, markers; the key, not its
    line, or the line's own marker would be refused), and its line must read
    back as exactly this key (code "key"): no control character, no "<" or
    ">" (with them the key could end the HTML comment, as "-->" or "--!>"
    does, and show the rest as text), and one line, for strip_key, from
    which MARKER_RE reads the whole key. A "--" is allowed: GitHub allows it
    in a repository name, which every key holds."""
    reason = guard.check_post("the key", key, repo=repo, public=public,
                              deny_patterns=deny_patterns, secrets=secrets)
    if reason:
        return "check", reason
    if any(unicodedata.category(ch) == "Cc" for ch in key):
        return "key", "the key contains a control character"
    for part in ("<", ">"):
        if part in key:
            return "key", "the key contains %r" % part
    line = review.key_line(key)
    if line.splitlines() != [line] or MARKER_RE.findall(line) != [key]:
        return "key", "the key does not read back from its key line"
    return None


def _write_snapshot(workdir: str, snapshot: Tuple[str, str]) -> None:
    """Give an update or rereview session the issue as it is now, less its
    key line: the inspector adds that line itself when it writes the issue."""
    draft = os.path.join(workdir, review.DRAFT_DIR)
    os.makedirs(draft, mode=0o700, exist_ok=True)
    title, body = snapshot
    for name, text in ((review.TITLE_FILE, title), (review.BODY_FILE, review.strip_key(body))):
        with open(os.path.join(draft, name), "w", encoding="utf-8") as fh:
            fh.write(text)


def _normal(text: str) -> str:
    """`text` with \\r\\n line endings as \\n and no surrounding whitespace."""
    return text.replace("\r\n", "\n").strip()


# The owner's sections of an issue body. A draft must not write anything a
# re-review could take for the owner's heading, so owner_feedback finds more
# forms of it than the heading forms (_heading_level), reading each line as
# GitHub shows it. Section ends are narrow: only a top-level # heading or
# <hN> tag at the very start of a raw line ends one (_end_level), so a
# draft can be held to more of the owner's text, never to less. Every
# pattern runs in linear time on a line, so a long draft cannot stall a run.
_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")  # Markdown's line endings
# ASCII only, a subset of what GitHub starts a heading with: after an <hN>
# tag name, only a space or a tab (CommonMark's HTML block start) or the >.
_SECTION_END_RE = re.compile(r"(#{1,6})(?:[ \t]|\Z)|<[hH]([1-6])(?:[ \t][^<>]*)?>")
_CONTAINER_RE = re.compile(r"( *)(?:(>) ?|(?:[-*+]|[0-9]{1,9}[.)]) +(?=\S))")
_ATX_RE = re.compile(r"(#{1,6})(?: |$)")
_HASHES_RE = re.compile(r"#+")
_HTML_HEADING_RE = re.compile(r"<h([1-6])(?:\s[^<>]*)?>")
_TAG_RE = re.compile(r"<[^<>]*>")
_EMPHASIS_WRAP_RE = re.compile(r"([*_]{1,3})(.+)\1")
_UNDERLINE_RE = re.compile(r"=+|-+")
_RULE_RE = re.compile(r"[-=*_ ]+")  # an underline or a thematic break
_FENCE_RE = re.compile(r"(`{3,})[^`]*|(~{3,}).*")
_HTML_BLOCK_RE = re.compile(r"<(pre|script|style|textarea)(?=[ >]|$)|<!--")
# for finding owner-feedback headings only
_ESCAPE_RE = re.compile(r"\\([!-/:-@\[-`{-~])")  # a backslash before ASCII punctuation
_COMMENT_MARK_RE = re.compile(r"<!--|-->")
_URL_RE = re.compile(r"://[^\s()<>\[\]]*")
_SPAN_START_RE = re.compile(r"(\*{1,3}|_{1,3})|<[^\W\d_]")
_CLOSING_TAG_RE = re.compile(r"</[^<>]*>")
_SPACES_RE = re.compile(r" *")
_WORD_RE = re.compile(r"\S+")
_SEPARATOR_RE = re.compile(  # a colon or a look-alike NFKC keeps, a dash, a | or hyphens
    "[:\N{RATIO}\N{MODIFIER LETTER COLON}\N{MODIFIER LETTER TRIANGULAR COLON}"
    "\N{MODIFIER LETTER RAISED COLON}\N{ARMENIAN FULL STOP}\N{HEBREW PUNCTUATION SOF PASUQ}"
    "\N{TWO DOT PUNCTUATION}](?!//)|[\N{EN DASH}\N{EM DASH}|]| -+(?= |$)")
_OWNER_RE, _FEEDBACK_RE = (re.compile(r"\?*".join("[%s?]" % ch for ch in word))
                           for word in ("owner", "feedback"))


@dataclasses.dataclass(frozen=True)
class _Line:
    """One line of a body as owner_feedback reads it."""
    raw: str  # as written
    text: str  # normalised, after its container prefixes, without surrounding spaces
    shown: str  # the same as GitHub shows it, for finding owner-feedback headings
    quotes: int  # the blockquote markers among those prefixes
    listed: bool  # True when a list marker is among them
    indent: int  # the widest run of spaces before a prefix or the text


def _flat(line: str) -> str:
    """`line` in NFKC, without format characters (such as a zero-width
    character, word joiner, BOM, soft hyphen or bidi control)."""
    return "".join(ch for ch in unicodedata.normalize("NFKC", line)
                   if unicodedata.category(ch) != "Cf")


def _containers(line: str) -> Tuple[str, int, bool, int]:
    """`line` with a tab as the spaces to the next multiple of four, every
    other whitespace character as a space and casefolded, less its leading
    spaces, blockquote markers and list markers and its surrounding spaces;
    with the number of blockquote markers, whether a list marker is among
    them and the widest run of spaces before a prefix or the text."""
    line = re.sub(r"\s", " ", line.expandtabs(4)).casefold()
    quotes, listed, indent, pos = 0, False, 0, 0
    match = _CONTAINER_RE.match(line)
    while match:
        indent = max(indent, len(match.group(1)))
        quotes += bool(match.group(2))
        listed = listed or not match.group(2)
        pos = match.end()
        match = _CONTAINER_RE.match(line, pos)
    rest = line[pos:]
    indent = max(indent, len(rest) - len(rest.lstrip(" ")))
    return rest.strip(), quotes, listed, indent


def _read_line(raw: str) -> _Line:
    """Read `raw` normalised (_flat, then _containers), and once more as
    GitHub shows it for `shown`: its character references decoded first
    (html.unescape, so &#101; is an e and &shy; a format character), then
    normalised with each backslash that escapes ASCII punctuation dropped."""
    text, quotes, listed, indent = _containers(_flat(raw))
    shown = _containers(_ESCAPE_RE.sub(r"\1", _flat(html.unescape(raw))))[0]
    return _Line(raw, text, shown, quotes, listed, indent)


def _letters_name(text: str) -> bool:
    """True when the letters of `text`, run together and without accents
    (NFKD), hold "owner" and "feedback". Each letter outside ASCII counts as
    any letter, a possible look-alike, and any number of them may also stand
    between two letters of a word."""
    letters = "".join(ch if ch.isascii() else "?"
                      for ch in unicodedata.normalize("NFKD", text) if ch.isalpha())
    return bool(_OWNER_RE.search(letters) and _FEEDBACK_RE.search(letters))


def _names_owner_feedback(text: str) -> bool:
    """True when `text` names owner and feedback (_letters_name) without
    its URLs (each from :// to the next space or bracket): read without its
    HTML tags, or with each < and > as a space, so the words of a tag count."""
    text = _URL_RE.sub(" ", text)
    return (_letters_name(_TAG_RE.sub(" ", text))
            or _letters_name(text.replace("<", " ").replace(">", " ")))


def _bares(text: str) -> Tuple[str, str]:
    """`text` without emphasis markers and with each run of spaces as one,
    once without its HTML tags and once with each < and > as a space."""
    text = text.replace("*", "").replace("_", "")
    return (" ".join(_TAG_RE.sub(" ", text).split()),
            " ".join(text.replace("<", " ").replace(">", " ").split()))


def _word_end(text: str, count: int) -> int:
    """Where the word after the first `count` words of `text` starts, or
    len(text): a word is a run of non-space characters with a letter or a
    digit in it."""
    for match in _WORD_RE.finditer(text):
        if any(ch.isalnum() for ch in match.group()):
            if not count:
                return match.start()
            count -= 1
    return len(text)


def _shown(text: str) -> str:
    """`text` without its HTML comments, as GitHub shows it: each from <!--
    to the next --> or to the end, and the text before a --> that no <!--
    on the line opens (a comment's end)."""
    parts: List[str] = []
    end, start = text.find("-->"), text.find("<!--")
    pos = end + 3 if end != -1 and (start == -1 or end < start) else 0
    while True:
        start = text.find("<!--", pos)
        if start == -1:
            parts.append(text[pos:])
            break
        parts.append(text[pos:start])
        end = text.find("-->", start + 4)
        if end == -1:
            break
        pos = end + 3
    return "".join(parts)


def _views(text: str) -> Tuple[str, str]:
    """The two readings of `text` owner_feedback checks: with the markers of
    its HTML comments as spaces, so a comment's words count, and as GitHub
    shows it (_shown)."""
    return _COMMENT_MARK_RE.sub(" ", text).strip(), _shown(text).strip()


def _span_text(text: str) -> str:
    """The text of the spans `text` starts with, one after another with only
    spaces between them, run together. A span runs from an emphasis run (*
    to ***, _ to ___) to the next identical run, where an _ run that a letter
    or a digit follows is inside a word and does not count, or from an HTML
    tag (< and a letter, so not a comment) to its first closing tag; when
    there is none, to the end."""
    parts: List[str] = []
    match = _SPAN_START_RE.match(text)
    while match:
        run = match.group(1)
        if run:
            start, stop = match.end(), text.find(run, match.end())
            while (stop != -1 and run[0] == "_" and stop + len(run) < len(text)
                   and text[stop + len(run)].isalnum()):
                stop = text.find(run, stop + 1)
            after = stop + len(run)
        else:
            close = _CLOSING_TAG_RE.search(text, match.end())
            start, stop = match.start(), close.start() if close else -1
            after = close.end() if close else -1
        if stop == -1:
            parts.append(text[start:])
            break
        parts.append(text[start:stop])
        match = _SPAN_START_RE.match(text, _SPACES_RE.match(text, after).end())
    return " ".join(parts)


def _label_names(bare: str) -> bool:
    """True when the text of `bare` before a separator has at most six words
    (_word_end) and names owner and feedback. A separator is a colon, or a
    colon look-alike that NFKC keeps, unless // follows it; an en or em dash;
    a |; or a run of hyphens with a space before it and a space or the end
    after it. Only the last separator in reach is tried: a longer text names
    whatever a shorter one does."""
    reach, last = _word_end(bare, 6), -1
    for separator in _SEPARATOR_RE.finditer(bare):
        if separator.start() > reach:
            break
        last = separator.start()
    return last != -1 and _names_owner_feedback(bare[:last])


def _wrapped(text: str) -> bool:
    """True when the whole of `text`, less a colon after it, is one span of
    emphasis (* to ***, _ to ___)."""
    if text.endswith(":"):
        text = text[:-1].rstrip()
    match = _EMPHASIS_WRAP_RE.fullmatch(text)
    return bool(match and match.group(2).strip() and match.group(1) not in match.group(2))


def _heading_level(text: str) -> Optional[int]:
    """The level of a line in a heading form, from its text after the
    container prefixes, or None; setext headings are found elsewhere. An ATX
    heading has its level (1 to 6), a line holding an HTML heading tag the
    tag's level, and a line wrapped in emphasis, or one of at most six words
    that ends with a colon once its emphasis markers are gone (a label),
    level 7."""
    match = _ATX_RE.match(text)
    if match:
        return len(match.group(1))
    levels = [int(tag.group(1)) for tag in _HTML_HEADING_RE.finditer(text)]
    if levels:
        return min(levels)
    words = text.replace("*", "").replace("_", "").split()
    if _wrapped(text) or (words and words[-1].endswith(":") and len(words) <= 6
                          and any(ch.isalnum() for word in words for ch in word)):
        return 7
    return None


def _view_level(text: str) -> Optional[int]:
    """The level of an owner-feedback heading with this text (one of
    _views), or None. It is
    - a line in a heading form (_heading_level) that names owner and
      feedback, with that level;
    - a line that starts with a run of # whose first six words after it,
      without their markup, name them (a # lead-in), with the run's length
      up to 6;
    - a line of at most six words once its tags and emphasis markers are
      gone that names them, whatever its markup;
    - a line whose spans name them (a span lead-in, _span_text);
    - a line whose text before a separator names them (a label lead-in,
      _label_names, with or without its tags);
    the last three with level 7, or the length of a run of # it starts with.
    Any other line, such as a longer one that names them only after its
    lead-in, is prose."""
    level = _heading_level(text)
    if level is not None and _names_owner_feedback(text):
        return level
    hashes = _HASHES_RE.match(text)
    if hashes and any(_names_owner_feedback(bare[:_word_end(bare, 6)])
                      for bare in _bares(text[hashes.end():])):
        return min(len(hashes.group()), 6)
    bares = _bares(text)
    if ((_word_end(bares[0], 6) == len(bares[0]) and _names_owner_feedback(text))
            or _names_owner_feedback(_span_text(text))
            or any(_label_names(bare) for bare in bares)):
        return min(len(hashes.group()), 6) if hashes else 7
    return None


def _owner_level(text: str) -> Optional[int]:
    """The level of an owner-feedback heading with this text, or None: the
    lowest of its views' (_view_level)."""
    levels = [level for level in map(_view_level, _views(text)) if level is not None]
    return min(levels) if levels else None


def _paragraph_starts(lines: List[_Line]) -> List[Optional[int]]:
    """For each line, the first line of its paragraph, or None for a line in
    none: a blank line, an ATX heading, an underline or thematic break, or a
    code fence's own line. A list item or another blockquote depth starts a
    new paragraph."""
    starts: List[Optional[int]] = []
    for i, line in enumerate(lines):
        if not line.text or (_ATX_RE.match(line.text) or _RULE_RE.fullmatch(line.text)
                             or _FENCE_RE.fullmatch(line.text)):
            starts.append(None)
        elif (i and starts[i - 1] is not None and not line.listed
              and line.quotes == lines[i - 1].quotes):
            starts.append(starts[i - 1])
        else:
            starts.append(i)
    return starts


def _fenced(lines: List[_Line]) -> List[bool]:
    """For each line, True when it is in a code fence, its own lines
    included. A fence opens at three or more backticks or tildes after at
    most three spaces and the container prefixes, and closes at a line of
    the same character, at least as many and nothing else, or at the end.
    An HTML <pre>, <script>, <style> or <textarea> block, or an HTML
    comment, counts as a fence up to the line that holds its end tag."""
    inside: List[bool] = []
    fence: Optional[str] = None  # a code fence's opening run
    html_end: Optional[str] = None  # the end tag an HTML block waits for
    for line in lines:
        if html_end is not None:
            inside.append(True)
            if html_end in line.text:
                html_end = None
            continue
        if fence is not None:
            inside.append(True)
            if (line.indent <= 3 and line.text.startswith(fence)
                    and line.text == fence[0] * len(line.text)):
                fence = None
            continue
        block = _HTML_BLOCK_RE.match(line.text) if line.indent <= 3 else None
        if block:
            end = "</%s>" % block.group(1) if block.group(1) else "-->"
            html_end = None if end in line.text[block.end():] else end
            inside.append(True)
            continue
        match = _FENCE_RE.fullmatch(line.text) if line.indent <= 3 else None
        if match:
            fence = match.group(1) or match.group(2)
        inside.append(match is not None)
    return inside


def _owner_units(lines: List[_Line], starts: List[Optional[int]]
                 ) -> List[Optional[Tuple[int, int]]]:
    """For each line, (last line, level) of the owner-feedback heading it is
    part of, or None. A heading is a line, inside a code fence too, or a
    part of one between line separators that Markdown does not break at
    (such as U+2028), or a paragraph read as one line (its line breaks as
    spaces), or a paragraph over an underline (= level 1, - level 2). Where
    headings overlap, the lowest level and the furthest last line count."""
    units: List[Optional[Tuple[int, int]]] = [None] * len(lines)

    def mark(first: int, last: int, level: int) -> None:
        for k in range(first, last + 1):
            old = units[k]
            units[k] = (max(last, old[0]), min(level, old[1])) if old else (last, level)

    for i, line in enumerate(lines):
        parts = line.raw.splitlines()
        texts = [line.shown] + ([_read_line(part).shown for part in parts]
                                if len(parts) > 1 else [])
        levels = [level for level in map(_owner_level, texts) if level is not None]
        if levels:
            mark(i, i, min(levels))
    for first in sorted({start for start in starts if start is not None}):
        last = first
        while last + 1 < len(lines) and starts[last + 1] == first:
            last += 1
        text = " ".join(line.shown for line in lines[first:last + 1])
        level = _owner_level(text) if last > first else None
        if level is not None:
            mark(first, last, level)
        under = lines[last + 1].text if last + 1 < len(lines) else ""
        if _UNDERLINE_RE.fullmatch(under) and any(map(_names_owner_feedback, _views(text))):
            mark(first, last, 1 if under[0] == "=" else 2)
    return units


def _end_level(lines: List[_Line], fenced: List[bool], i: int) -> Optional[int]:
    """The level of the top-level heading that line i is, which ends an
    owner section of that level or a deeper one, or None. Only the raw line
    counts, outside code fences and HTML blocks (_fenced): a run of one to
    six # at its very start followed by a space, a tab or its end, or an
    <h1> to <h6> tag (any case) that starts it, with a space or a tab
    before any attributes. Nothing else ends a section: no underline, no
    heading after a blockquote marker, a list marker or a space, no bold or
    label line, no heading tag later in the line or with other whitespace
    after its name, and no character that only normalises to #."""
    match = None if fenced[i] else _SECTION_END_RE.match(lines[i].raw)
    if match is None:
        return None
    return len(match.group(1)) if match.group(1) else int(match.group(2))


def _section_text(raws: List[str]) -> str:
    """A section's lines as written, each right-stripped, runs of blank
    lines as one and no blank line around them, joined by \\n."""
    out: List[str] = []
    for raw in raws:
        line = raw.rstrip()
        if line or (out and out[-1]):
            out.append(line)
    while out and not out[-1]:
        out.pop()
    return "\n".join(out)


def owner_feedback(body: str) -> List[str]:
    """The owner-feedback sections of `body`, in order (_section_text). A
    section starts at an owner-feedback heading (_owner_units) and runs to
    the next top-level heading of its level or a higher one (_end_level),
    or to the end. Lines end where Markdown ends them: at \\n, \\r\\n or a
    lone \\r."""
    raws = _LINE_BREAK_RE.split(body)
    lines = [_read_line(raw) for raw in raws]
    fenced = _fenced(lines)
    units = _owner_units(lines, _paragraph_starts(lines))
    sections: List[str] = []
    current: Optional[List[str]] = None
    level, last = 0, -1
    for i, raw in enumerate(raws):
        if current is not None and i > last:
            end = _end_level(lines, fenced, i)
            if end is not None and end <= level:
                sections.append(_section_text(current))
                current = None
        if current is None:
            unit = units[i]
            if unit is not None:
                (last, level), current = unit, [raw]
            continue
        current.append(raw)
    if current is not None:
        sections.append(_section_text(current))
    return sections


def owner_feedback_refusal(kind: str, body: str, issue_body: Optional[str]) -> Optional[str]:
    """Why a draft's `body` must not be written, for its owner-feedback
    sections, or None. Only the owner writes such a section, and a rereview
    takes its instructions from it, so a draft never adds, changes or drops
    one: a create's body has none, and an update's or a rereview's has
    exactly those of the issue it was given (`issue_body`, whose key line
    does not count), as owner_feedback gives them."""
    sections = owner_feedback(body)
    if kind == "create":
        return "the body has an Owner feedback heading" if sections else None
    if sections != owner_feedback(review.strip_key(issue_body or "")):
        return "the body does not keep the issue's Owner feedback as it was"
    return None


def _same_text(draft: review.Draft, snapshot: Tuple[str, str]) -> bool:
    """True when a rereview's draft is the issue it was given: the same title,
    and the same body once the key line is gone, both stripped."""
    title, body = snapshot
    return (title.strip() == draft.title.strip()
            and review.strip_key(body).strip() == draft.body.strip())


class ProposalRunner:
    """Runs a list of proposal actions in the order that protects private source.

    `code_dirs` maps a repo to its extracted source; `trees` lists (repo, directory) pairs, one per tree made: the
    directory holds an archive and source (what a purge deletes)."""

    def __init__(self, cfg, deps: Deps, gh: GitHub, state: State, now: datetime.datetime,
                 work: str, outcome: Outcome, code_dirs: Dict[str, str],
                 trees: List[Tuple[str, str]]):
        self.cfg, self.deps, self.gh, self.state, self.now = cfg, deps, gh, state, now
        self.work, self.outcome = work, outcome
        self.code_dirs, self.trees = code_dirs, trees

    def public_repos(self) -> List[str]:
        cfg = self.cfg
        public = [p.repo for p in cfg.projects if p.public]
        if cfg.pipeline_repo.public and cfg.pipeline_repo.repo:
            public.append(cfg.pipeline_repo.repo)
        return public

    def fetch_sources(self, repos) -> List[str]:
        """Download and unpack the source of every repo that has none yet. A
        repo whose source cannot be had is left out: its actions are skipped
        and no failure is counted. Returns the repos that could not be had.
        Every directory is new, whichever runner makes it."""
        failed = []
        for repo in dict.fromkeys(repos):
            if repo in self.code_dirs:
                continue
            try:
                parent = os.path.join(self.work, "fetched")
                os.makedirs(parent, mode=0o700, exist_ok=True)
                base = tempfile.mkdtemp(dir=parent)
            except OSError as exc:
                logger.warning("cannot fetch the source of %s: %s", repo, error_text(exc))
                failed.append(repo)
                continue
            self.trees.append((repo, base))  # a purge also removes a partial one
            try:
                archive = os.path.join(base, "source.tar")
                self.gh.tarball(repo, archive)
                self.code_dirs[repo] = osv.extract_tarball(archive, os.path.join(base, "src"))
            except (GhError, osv.OsvError, OSError) as exc:
                logger.warning("cannot fetch the source of %s: %s", repo, error_text(exc))
                failed.append(repo)
        return failed

    def run(self, todo: List[proposals.Action], extra_private=()) -> None:
        """Run the actions, private repos first. Before the first public session
        starts, the private source trees, the earlier sessions' files and every
        path in `extra_private` are deleted, so a public session cannot read them."""
        out = self.outcome
        public = set(self.public_repos())
        todo = sorted(todo, key=lambda a: a.repo in public)  # stable within each group
        purged = False
        for index, action in enumerate(todo):
            try:
                if action.repo in public and not purged:
                    purged = True
                    self._purge_private(public, range(index), extra_private)
                self._act(action, index)
            except RunWide as exc:
                out.session_error = str(exc)
                logger.error("proposal sessions stopped: %s", exc)
                break

    def _purge_private(self, public: Set[str], private_indexes, extra_private=()) -> None:
        """Delete everything this run made for non-public repos: unpacked
        source, session workdirs, guard and panel configs, plus `extra_private`.
        Fails closed."""
        paths = [tree for repo, tree in self.trees if repo not in public]
        paths += list(extra_private)
        for i in private_indexes:
            paths += [os.path.join(self.work, "session-%d" % i),
                      os.path.join(self.work, "guard-%d.json" % i),
                      os.path.join(self.work, "panel-%d.json" % i)]
        try:
            for path in paths:
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                elif os.path.lexists(path):
                    os.unlink(path)
        except OSError as exc:
            logger.error("cannot delete private files before public sessions: %s",
                         error_text(exc))
            raise RunWide("cleanup") from None
        left = [p for p in paths if os.path.lexists(p)]
        if left:
            logger.error("private files remain: %d path(s)", len(left))
            raise RunWide("cleanup")
        for repo in list(self.code_dirs):
            if repo not in public:
                del self.code_dirs[repo]

    def _guard_config(self, workdir: str, path: str) -> List[str]:
        """The session writes files under its directories and nothing on GitHub."""
        cfg = self.cfg
        write_dirs = [workdir] + list(cfg.extra_write_dirs)
        write_json(path, {
            "write_dirs": write_dirs, "write_repos": [],
            "public_repos": self.public_repos(),
            "deny_patterns": private_patterns(cfg), "allowed_labels": [],
            "dry_run": False})
        os.chmod(path, 0o600)
        return write_dirs

    def _snapshot(self, action: proposals.Action) -> Optional[Tuple[str, str]]:
        """The (title, body) of the issue an update or a rereview starts from,
        read with the host's gh. None when no session runs: the update's issue
        is closed or held (its findings are held), the rereview's issue is no
        longer ours (nothing is reported), or GitHub cannot be read (a warning,
        and no failure is counted)."""
        repo, n = action.repo, action.issue_no
        try:
            st = self.gh.issue_status(repo, n)
            if action.kind == "update" and (st.state != "OPEN" or proposals._holds(st.labels)):
                logger.info("%s is no longer open for an update; held",
                            guard.mask_tokens(action.key))
                self.outcome.held.update(f.key for f in action.findings)
                return None
            if action.kind == "rereview" and proposals._hands_off(st):
                logger.info("%s#%d is closed or in the pipeline; no re-review", repo, n)
                return None
            return self.gh.issue_text(repo, n)
        except GhError as exc:
            logger.warning("cannot read %s#%d before its %s session; skipped: %s", repo, n,
                           action.kind, error_text(exc))
            return None

    def _act(self, action: proposals.Action, index: int) -> None:
        out, cfg = self.outcome, self.cfg
        code_dir = self.code_dirs.get(action.repo)
        if code_dir is None:
            logger.warning("no source for %s this run; %s %s skipped, no failure counted",
                           action.repo, action.kind, guard.mask_tokens(action.key))
            return
        snapshot = None
        read_at = self.now  # a create reads no issue: a failed review keeps the run's time
        if action.kind in ("update", "rereview"):
            # Taken before the read, not at the job's start or the session's
            # end: an edit made while earlier sessions ran is in the snapshot
            # and reviewed now; only one made after the read ends the wait of
            # a failed review.
            read_at = self.deps.clock() - EDIT_TIME_STEP
            snapshot = self._snapshot(action)
            if snapshot is None:
                return
        public = action.repo in self.public_repos()
        refused = key_refusal(action.key, repo=action.repo, public=public,
                              deny_patterns=private_patterns(cfg),
                              secrets=slack.registered_secrets())
        if refused:
            # The key goes into the prompt, input.json and the issue's key
            # line: refuse it before a token, a slot or a session is spent.
            code, reason = refused
            logger.warning("%s %r: %s; no session, nothing written", action.kind,
                           guard.mask_tokens(action.key), reason)
            held = self._failed(action, code, self._fallback_title(action, snapshot))
            if action.kind in ("create", "update") and not held:
                out.acted.extend(action.findings)
            return
        workdir = os.path.join(self.work, "session-%d" % index)
        try:
            # Never one made before this session: verify would take the files
            # in it for this session's review.
            os.mkdir(workdir, 0o700)
        except FileExistsError:
            logger.error("session-%d exists already in the work directory; it is never reused",
                         index)
            raise RunWide("config") from None
        guard_path = os.path.join(self.work, "guard-%d.json" % index)
        panel_path = os.path.join(self.work, "panel-%d.json" % index)
        dependabot: List[dict] = []
        if action.key.startswith(proposals.CVE_PREFIX):
            try:
                dependabot = self.gh.dependabot_prs(action.repo)
            except GhError as exc:
                logger.warning("cannot list Dependabot PRs of %s: %s", action.repo,
                               error_text(exc))
        try:
            token = session.mint_token(self.deps.runner, cfg.session_app, action.repo,
                                       session.SESSION_PERMISSIONS)
            with open(os.path.join(workdir, "input.json"), "w", encoding="utf-8") as fh:
                json.dump(proposals.session_input(action, public=public, dependabot_prs=dependabot,
                                                  code_dir=code_dir), fh, indent=1)
            if snapshot is not None:
                _write_snapshot(workdir, snapshot)
            write_dirs = self._guard_config(workdir, guard_path)
            rc = cfg.review
            review.write_panel_config(panel_path, review.PanelConfig(
                workdir, rc.llm_team, rc.team_config, rc.team, rc.timeout_seconds,
                rc.min_responders, action.repo, action.kind))
            for directory in [workdir, code_dir] + write_dirs:
                if inside(guard_path, directory):
                    raise ValueError("the guard config must be outside the session's directories")
                if inside(panel_path, directory):
                    raise ValueError("the panel config must be outside the session's directories")
            prompt = proposals.render_prompt(action, workdir=workdir, code_dir=code_dir,
                                             public=public,
                                             review_commands=review_commands(panel_path))
            if action.kind == "create":
                # A create session takes one of the day's slots before it
                # starts, so a session that files nothing still counts.
                self.state.add_created(self.now, cfg.timezone)
            result = session.run_session(
                self.deps.runner, cfg, prompt=prompt, workdir=workdir,
                tools=session.PROPOSAL_TOOLS, gh_token=token, guard_cfg_path=guard_path,
                add_dirs=[code_dir])
        except session.SessionError as exc:
            raise RunWide(str(exc)) from None
        except ValueError as exc:
            logger.error("session setup refused for %s: %s", guard.mask_tokens(action.key),
                         error_text(exc))
            raise RunWide("config") from None
        out.sessions += 1
        if not result.ok:
            logger.warning("session for %s %s ended rc!=0 (timed out: %s)", action.kind,
                           guard.mask_tokens(action.key), result.timed_out)
        self._after_session(action, workdir, token, snapshot, public, read_at)

    # -- after the session -------------------------------------------------

    def _ref(self, action: proposals.Action) -> str:
        return "%s#%d" % (action.repo, action.issue_no)

    def _after_session(self, action: proposals.Action, workdir: str, token: str,
                       snapshot: Optional[Tuple[str, str]], public: bool,
                       read_at: datetime.datetime) -> None:
        """Write a draft that passed its review; for any other verdict write
        nothing and say why. A create's or an update's findings are reported
        whatever happened, unless they are held. `read_at` stamps a failed
        review (see _review_failed)."""
        verdict = review.verify(workdir, min_responders=self.cfg.review.min_responders)
        if verdict.outcome == "pass":
            held = self._write(action, verdict, token, snapshot, public)
        else:
            held = self._not_passed(action, verdict, snapshot, read_at)
        if action.kind in ("create", "update") and not held:
            self.outcome.acted.extend(action.findings)

    def _fallback_title(self, action: proposals.Action,
                        snapshot: Optional[Tuple[str, str]]) -> str:
        """A note's title when the draft's cannot be used: the issue's for an
        update or a rereview, the first finding's for a create."""
        if snapshot is not None:
            return snapshot[0]
        return action.findings[0].title if action.findings else action.key

    def _note(self, action: proposals.Action, title: str, code: str, points=(),
              **values) -> None:
        created = action.kind == "create"
        self.outcome.thread_notes.append((None if created else self._ref(action),
                                          messages.review_note(title, created=created, code=code,
                                                               points=points, **values)))

    def _left_alone(self, action: proposals.Action) -> bool:
        """For an update or a rereview that writes nothing: True when its
        issue, read once more, is no longer the inspector's. That is closed or
        in the pipeline, or for an update a state begin_update would hold (its
        findings are then held). Nothing is then recorded or reported. A read
        error is a warning and gives False."""
        if action.kind not in ("update", "rereview"):
            return False
        try:
            st = self.gh.issue_status(action.repo, action.issue_no)
        except GhError as exc:
            logger.warning("cannot read %s again: %s", self._ref(action), error_text(exc))
            return False
        if action.kind == "update" and (st.state != "OPEN" or proposals._holds(st.labels)):
            logger.info("%s is no longer open for an update; held",
                        guard.mask_tokens(action.key))
            self.outcome.held.update(f.key for f in action.findings)
            return True
        if action.kind == "rereview" and proposals._hands_off(st):
            logger.info("%s left the proposal flow during its re-review; left alone",
                        self._ref(action))
            return True
        return False

    def _failed(self, action: proposals.Action, code: str, title: str, **values) -> bool:
        """Nothing (more) is written: count a failed attempt and say why.
        Returns True, with nothing counted or said, when the issue of an update
        or a rereview is no longer the inspector's (see _left_alone)."""
        if self._left_alone(action):
            return True
        out = self.outcome
        stuck = proposals.record_failure(self.state, action.key, self.cfg.limits.retry_limit)
        if action.kind == "rereview":
            out.rereviews.append((self._ref(action), action.issue_no,
                                  "review-stuck" if stuck else "pending"))
        else:
            out.states[action.key] = "%s-%s" % (action.kind, "stuck" if stuck else "retry")
        self._note(action, title, code, **values)
        return False

    def _not_passed(self, action: proposals.Action, verdict: review.Verdict,
                    snapshot: Optional[Tuple[str, str]], read_at: datetime.datetime) -> bool:
        """Say why nothing is written. Returns True when the issue turned out
        to be no longer the inspector's (see _left_alone)."""
        if verdict.outcome == "fail":
            return self._review_failed(action, verdict, read_at)
        title = (verdict.draft.title if verdict.draft is not None
                 else self._fallback_title(action, snapshot))
        if verdict.outcome == "unavailable":
            panel = verdict.rounds[-1].panel
            logger.warning("%s %s: the review panel had %d of %d answers needed; nothing written",
                           action.kind, guard.mask_tokens(action.key), panel.responded,
                           panel.min_responders)
            return self._failed(action, "unavailable", title, responded=panel.responded,
                                needed=panel.min_responders)
        logger.warning("%s %s: the review files are not usable (%s); nothing written",
                       action.kind, guard.mask_tokens(action.key), verdict.reason)
        return self._failed(action, "invalid", title)

    def _review_failed(self, action: proposals.Action, verdict: review.Verdict,
                       read_at: datetime.datetime) -> bool:
        """The draft did not pass: write nothing, remember the evidence it
        covered (review_waiting holds the key until it is worth another try)
        and say where it stuck, with the points of its last round. The failure
        is stamped `read_at`: for an update or a rereview a time just before
        its issue was read, so only a later edit is new evidence; for a create
        the run's start. Returns True, with nothing remembered or said, as
        _failed does."""
        if self._left_alone(action):
            return True
        out, cfg = self.outcome, self.cfg
        last = verdict.rounds[-1]
        cve = action.key.startswith(proposals.CVE_PREFIX)
        ids = {i for f in action.findings for i in f.ids} if cve else ()
        proposals.record_review_failure(self.state, action.key, ids, read_at)
        stage = messages.stage_text(not last.eng_pass, not last.team_pass)
        points = ["plan-eng-review: " + p for p in last.eng_points]
        points += ["[%s] %s" % (p.member, p.text) for p in last.confirmed_points]
        retry = (local_day(read_at, cfg.timezone)
                 + datetime.timedelta(days=proposals.REVIEW_RETRY_DAYS)).strftime("%m-%d")
        title = verdict.draft.title
        if action.kind == "create":
            out.states[action.key] = "review-failed"
            out.root_notes[action.key] = messages.stuck_at(title, stage)
            code = "review-cve" if cve else "review"
        elif action.kind == "update":
            # plan_actions makes update actions only for CVE keys (a new
            # advisory folded into the repo's open CVE proposal), so the CVE
            # note fits every update.
            out.states[action.key] = "unchanged"
            code = "review-cve"
        else:
            out.rereviews.append((self._ref(action), action.issue_no, "unchanged"))
            code = "review-edit"
        logger.info("%s %s: the draft did not pass its review (%s); nothing written",
                    action.kind, guard.mask_tokens(action.key), stage)
        self._note(action, title, code, points=points, stage=stage, retry=retry)
        return False

    def _write(self, action: proposals.Action, verdict: review.Verdict, token: str,
               snapshot: Optional[Tuple[str, str]], public: bool) -> bool:
        """File a draft that passed its review. Every text is checked before
        anything is written, and the write token is minted only then. Returns
        True when the issue turned out to be no longer the inspector's (an
        update's findings are then held)."""
        cfg, draft = self.cfg, verdict.draft
        unchanged = action.kind == "rereview" and _same_text(draft, snapshot)
        texts = [] if unchanged else [("the title", draft.title), ("the body", draft.body)]
        if action.kind == "update":
            if draft.update_comment is None:
                logger.warning("update %s: the draft has no update comment; nothing written",
                               guard.mask_tokens(action.key))
                return self._failed(action, "invalid", draft.title)
            texts.append(("the update comment", draft.update_comment))
        total = len(verdict.rounds)
        comments = [review.comment_body(rnd, total) for rnd in verdict.rounds]
        texts += [("the round %d review comment" % rnd.number, text)
                  for rnd, text in zip(verdict.rounds, comments)]
        deny = private_patterns(cfg)
        for what, text in texts:
            reason = guard.check_post(what, text, repo=action.repo, public=public,
                                      deny_patterns=deny, secrets=[token])
            if reason:
                logger.warning("%s %s: %s; nothing written", action.kind,
                               guard.mask_tokens(action.key), reason)
                return self._failed(action, "check", self._fallback_title(action, snapshot))
        reason = owner_feedback_refusal(action.kind, draft.body,
                                        snapshot[1] if snapshot is not None else None)
        if reason:
            logger.warning("%s %s: %s; nothing written", action.kind,
                           guard.mask_tokens(action.key), reason)
            return self._failed(action, "owner-feedback", self._fallback_title(action, snapshot))
        if action.kind == "update" and (
                len(proposals.in_body(action.findings, draft.body)) < len(action.findings)):
            logger.warning("update %s: the draft leaves out a new advisory; nothing written",
                           guard.mask_tokens(action.key))
            return self._failed(action, "advisories", draft.title)
        try:
            write_token = session.mint_token(self.deps.runner, cfg.session_app, action.repo,
                                             session.TOKEN_PERMISSIONS)
        except session.SessionError as exc:
            raise RunWide(str(exc)) from None
        writer = GitHub(self.deps.runner, token=write_token)
        body = draft.body.rstrip() + "\n\n" + review.key_line(action.key)
        posts = [text + "\n\n" + review.marker(rnd) for rnd, text in zip(verdict.rounds, comments)]
        if action.kind == "create":
            self._file_new(action, writer, draft.title, body, posts)
            return False
        if action.kind == "update":
            return self._file_update(action, writer, draft, body, posts, snapshot)
        self._file_rereview(action, writer, draft, body, posts, snapshot, unchanged)
        return False

    def _file_new(self, action: proposals.Action, writer: GitHub, title: str, body: str,
                  posts: List[str]) -> None:
        out = self.outcome
        try:
            number = writer.create_issue(action.repo, title, body, PROPOSAL_LABELS)
        except GhError as exc:
            logger.warning("cannot create the issue of %s: %s", guard.mask_tokens(action.key),
                           error_text(exc))
            number = self._find_new(action)
            if number is not None and not self._reads_as_draft(action.repo, number, title, body):
                # No review goes on text the panel did not see. The issue
                # keeps no passing marker, so the next daily run closes it.
                number = None
            if number is None:
                self._failed(action, "github", title)
                return
        ref = "%s#%d" % (action.repo, number)
        try:
            for text in posts:
                writer.comment(action.repo, number, text)
        except GhError as exc:
            logger.warning("cannot post the review of the new issue %s: %s", ref, error_text(exc))
            self._close_new(action, number)
            self._failed(action, "github", title)
            return
        proposals.record_created(self.state, action, ref, self.now, body=body)
        out.created_refs.append(ref)
        result = self._apply_review(action.repo, number)
        if result is not None:
            out.states[action.key] = result

    def _find_new(self, action: proposals.Action) -> Optional[int]:
        """The issue a failed `gh issue create` may have made all the same,
        found by its key line with the host's gh; None when there is none."""
        try:
            return proposals.verify_created(self.gh, action.repo, action.key,
                                            self.cfg.session_app.login)
        except GhError as exc:
            logger.warning("cannot look for the issue of %s: %s", guard.mask_tokens(action.key),
                           error_text(exc))
            return None

    def _reads_as_draft(self, repo: str, number: int, title: str, body: str) -> bool:
        """True when the issue that _find_new found reads as the reviewed
        draft: the same title, and the same body without its key line, once
        line endings are \\n and surrounding whitespace is gone. A read error
        gives False."""
        ref = "%s#%d" % (repo, number)
        try:
            live_title, live_body = self.gh.issue_text(repo, number)
        except GhError as exc:
            logger.warning("cannot read %s, found after its create failed: %s", ref,
                           error_text(exc))
            return False
        if (_normal(live_title) == _normal(title)
                and _normal(review.strip_key(live_body)) == _normal(review.strip_key(body))):
            return True
        logger.warning("%s, found after its create failed, does not read as the reviewed "
                       "draft; no review is posted on it", ref)
        return False

    def _close_new(self, action: proposals.Action, number: int) -> None:
        """Close a new issue whose review comments are not all there, as not
        planned, then say why (the comment comes second, so it never claims a
        close that failed). Errors are only logged: an open issue without a
        passing review marker is closed by the next daily run."""
        repo = action.repo
        try:
            self.gh.close_not_planned(repo, number)
            self.gh.comment(repo, number, proposals.unreviewed_comment(action.key))
        except GhError as exc:
            logger.warning("cannot close the unreviewed issue %s#%d: %s", repo, number,
                           error_text(exc))

    def _changed(self, action: proposals.Action, snapshot: Tuple[str, str]) -> Optional[str]:
        """None when the issue still reads as the snapshot the session got;
        otherwise the note code: "changed", or "github" when it cannot be read."""
        try:
            current = self.gh.issue_text(action.repo, action.issue_no)
        except GhError as exc:
            logger.warning("cannot read %s again: %s", self._ref(action), error_text(exc))
            return "github"
        if tuple(current) != tuple(snapshot):
            logger.warning("%s changed during its review; nothing written", self._ref(action))
            return "changed"
        return None

    def _file_update(self, action: proposals.Action, writer: GitHub, draft: review.Draft,
                     body: str, posts: List[str], snapshot: Tuple[str, str]) -> bool:
        repo, n, out = action.repo, action.issue_no, self.outcome
        try:
            if not proposals.begin_update(self.gh, repo, n):
                logger.info("%s is no longer open for an update; held",
                            guard.mask_tokens(action.key))
                out.held.update(f.key for f in action.findings)
                return True
            failure = self._changed(action, snapshot)
        except GhError as exc:
            logger.warning("cannot start the update of %s: %s", self._ref(action), error_text(exc))
            failure = "github"
        if failure is None:
            try:
                writer.edit_issue(repo, n, draft.title, body)
                writer.comment(repo, n, draft.update_comment)
                for text in posts:
                    writer.comment(repo, n, text)
            except GhError as exc:
                logger.warning("cannot write the update of %s: %s", self._ref(action),
                               error_text(exc))
                failure = "github"
        if failure is not None:
            # An edit without its new marker is reviewed again later; an issue
            # left as it was gets proposal-reviewed back when its review covers it.
            self._apply_review(repo, n)
            return self._failed(action, failure, draft.title)
        proposals.record_updated(self.state, action, self._ref(action))
        proposals.record_reviewed(self.state, action.key)
        out.updated += 1
        result = self._apply_review(repo, n)
        if result is not None:
            out.states[action.key] = result
        return False

    def _file_rereview(self, action: proposals.Action, writer: GitHub, draft: review.Draft,
                       body: str, posts: List[str], snapshot: Tuple[str, str],
                       unchanged: bool) -> None:
        repo, n = action.repo, action.issue_no
        try:
            hands_off = proposals._hands_off(self.gh.issue_status(repo, n))
        except GhError as exc:
            logger.warning("cannot read %s again: %s", self._ref(action), error_text(exc))
            self._failed(action, "github", draft.title)
            return
        if hands_off:
            # Closed or in the pipeline during the session: not ours to write
            # any more. No report line and no failed attempt.
            logger.info("%s left the proposal flow during its re-review; left alone",
                        self._ref(action))
            return
        failure = self._changed(action, snapshot)
        if failure is None:
            try:
                if not unchanged:
                    writer.edit_issue(repo, n, draft.title, body)
                for text in posts:
                    writer.comment(repo, n, text)
            except GhError as exc:
                logger.warning("cannot write the re-review of %s: %s", self._ref(action),
                               error_text(exc))
                failure = "github"
        if failure is not None:
            self._failed(action, failure, draft.title)
            return
        proposals.record_reviewed(self.state, action.key)
        result = self._apply_review(repo, n)
        if result is not None:
            self.outcome.rereviews.append((self._ref(action), n, result))

    def _apply_review(self, repo: str, n: int) -> Optional[str]:
        """Swap the label with the host's gh after the review just posted:
        "reviewed" or "pending". None when the issue is no longer ours or
        cannot be read; neither is reported."""
        try:
            result = proposals.apply_review(self.gh, repo, n, self.cfg.session_app.login)
        except GhError as exc:
            logger.warning("cannot judge the review of %s#%d: %s", repo, n, error_text(exc))
            return None
        return None if result == "hands-off" else result
