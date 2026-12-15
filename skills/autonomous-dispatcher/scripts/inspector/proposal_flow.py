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

from . import cilog, guard, messages, osv, proposals, review, session, slack
from .github import GhError, GitHub, marker_keys
from .jobs import error_text, write_json
from .messages import Item
from .model import Finding
from .proposals import issue_number
from .runner import Deps
from .state import State, local_day

logger = logging.getLogger("inspector.proposal_flow")

PROPOSAL_LABELS = ["proposal"]  # the labels of a new proposal
DETAIL_LOG_MAX = 200  # characters of a draft refusal's text that a warning shows
# R5 states that have no proposal to link
NO_LINK_CODES = ("create-retry", "create-stuck", "create-failed", "update-retry",
                 "update-stuck", "deferred", "review-failed")
TEAM_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "team_review.py")
# GitHub gives an issue's lastEditedAt in whole seconds, so a failed review of
# an issue is stamped this much before the clock reading taken just before
# the issue was read: an edit made after the read, in that same second, is
# still newer than the failure (review_waiting).
EDIT_TIME_STEP = datetime.timedelta(seconds=1)


def review_commands(panel_cfg_path: str) -> Tuple[str, ...]:
    """The shell commands that run the team review, one per round, round 1 first."""
    return tuple("python3 -I %s %s %d" % (shlex.quote(TEAM_SCRIPT), shlex.quote(panel_cfg_path), n)
                 for n in range(1, review.MAX_ROUNDS + 1))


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
    which marker_keys reads the whole key. A "--" is allowed: GitHub allows it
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
    if line.splitlines() != [line] or marker_keys(line) != [key]:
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


# The owner's feedback in an issue body. A draft must not write anything a
# re-review could take for the owner's heading, so owner_feedback_tail finds
# more forms of it than the heading forms (_heading_form), reading each line
# as written and as GitHub shows it. Where the owner's feedback ends is not
# computed (only a CommonMark-exact block parser could tell it the way
# GitHub does): a draft keeps everything from the first such heading to the
# end of the body. Every pattern runs in linear time on a line, so a long
# draft cannot stall a run.
_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")  # Markdown's line endings
_CONTAINER_RE = re.compile(r" *(?:(>) ?|(?:[-*+]|[0-9]{1,9}[.)]) +(?=\S))")
_ATX_RE = re.compile(r"#{1,6}(?: |$)")
_HASHES_RE = re.compile(r"#+")
_HTML_HEADING_RE = re.compile(r"<h[1-6](?:\s[^<>]*)?>")
_TAG_RE = re.compile(r"<[^<>]*>")
_EMPHASIS_WRAP_RE = re.compile(r"([*_]{1,3})(.+)\1")
_UNDERLINE_RE = re.compile(r"=+|-+")  # a setext underline (_breaks)
_FENCE_RE = re.compile(r"`{3,}[^`]*|~{3,}.*")  # a code fence's own line
_ESCAPE_RE = re.compile(r"\\([!-/:-@\[-`{-~])")  # a backslash before ASCII punctuation
_DECIMAL_REF_RE = re.compile(r"&#([0-9]+)")  # a decimal character reference's digits
_COMMENT_MARK_RE = re.compile(r"<!--|-->")
# A URL runs over printable ASCII other than ( ) < > [ ]: a space, a
# non-ASCII character or a bracket ends it (casefolded text).
_URL_RE = re.compile(r"https?://[!-'*-;=?-Z\\^-~]*")
_SPAN_START_RE = re.compile(r"(\*{1,3}|_{1,3})|<[^\W\d_]")
_SPACES_RE = re.compile(r" *")
_WORD_RE = re.compile(r"\S+")
_APOSTROPHES = "'\N{RIGHT SINGLE QUOTATION MARK}"
_HYPHENS = "-\N{HYPHEN}\N{NON-BREAKING HYPHEN}"  # the dashes that may join two letters
# Characters that look like a punctuation mark (a colon, a full stop, a
# comma, a semicolon, one bar or two, a double dagger, an exclamation or a
# question mark), letters among them: each is always a separator. NFKC
# keeps each one.
_LOOK_ALIKES = frozenset(
    "\N{RATIO}\N{MODIFIER LETTER COLON}\N{MODIFIER LETTER TRIANGULAR COLON}"
    "\N{MODIFIER LETTER RAISED COLON}\N{ARMENIAN FULL STOP}\N{HEBREW PUNCTUATION SOF PASUQ}"
    "\N{TWO DOT PUNCTUATION}\N{MODIFIER LETTER HALF TRIANGULAR COLON}"
    "\N{LISU LETTER TONE MYA TI}\N{LISU LETTER TONE NA PO}\N{LISU LETTER TONE MYA CYA}"
    "\N{LISU LETTER TONE MYA BO}\N{LISU LETTER TONE MYA NA}\N{LISU LETTER TONE MYA JEU}"
    "\N{LATIN LETTER DENTAL CLICK}\N{LATIN LETTER LATERAL CLICK}"
    "\N{LATIN LETTER ALVEOLAR CLICK}\N{LATIN LETTER RETROFLEX CLICK}"
    "\N{LATIN LETTER GLOTTAL STOP}")
_OWNER_RE, _FEEDBACK_RE = (re.compile(r"\?*".join("[%s?]" % ch for ch in word))
                           for word in ("owner", "feedback"))
_FILLERS = frozenset("\N{HANGUL CHOSEONG FILLER}\N{HANGUL JUNGSEONG FILLER}"
                     "\N{HANGUL FILLER}\N{HALFWIDTH HANGUL FILLER}")  # letters that show nothing
# The prefixes of the names of East Asian letters, kana and ideographic
# marks among them (such as U+30FC, U+3031 to U+3035 and U+303B)
_EAST_ASIAN = ("CJK ", "IDEOGRAPHIC ", "HIRAGANA ", "KATAKANA ", "HALFWIDTH KATAKANA ",
               "KATAKANA-HIRAGANA ", "VERTICAL KANA ", "VERTICAL IDEOGRAPHIC ",
               "HANGUL ", "HALFWIDTH HANGUL ", "BOPOMOFO ", "YI ")


@dataclasses.dataclass(frozen=True)
class _Line:
    """One line of a body as owner_feedback_tail reads it."""
    raw: str  # as written
    text: str  # normalised, after its container prefixes, without surrounding spaces
    shown: str  # the same as GitHub shows it, the second reading for owner-feedback headings
    quotes: int  # the blockquote markers among those prefixes
    listed: bool  # True when a list marker is among them
    blank: bool  # True when only spaces and tabs follow its container prefixes as written
    rule: bool  # True when it is a thematic break as written (_breaks)
    underline: bool  # True when it is a setext underline as written (_breaks)
    loose_rule: bool  # the same as `rule`, with any number of spaces before it
    loose_underline: bool  # the same as `underline`, with any number of spaces before it


def _flat(line: str) -> str:
    """`line` in NFKC, without format characters (such as a zero-width
    character, word joiner, BOM, soft hyphen or bidi control) and without
    the four Hangul fillers, which show nothing either."""
    return "".join(ch for ch in unicodedata.normalize("NFKC", line)
                   if unicodedata.category(ch) != "Cf" and ch not in _FILLERS)


def _prefixes(line: str) -> Tuple[int, int, bool]:
    """Where the text of `line` starts after its leading spaces, blockquote
    markers and list markers; with the number of blockquote markers and
    whether a list marker is among them."""
    quotes, listed, pos = 0, False, 0
    match = _CONTAINER_RE.match(line)
    while match:
        quotes += bool(match.group(1))
        listed = listed or not match.group(1)
        pos = match.end()
        match = _CONTAINER_RE.match(line, pos)
    return pos, quotes, listed


def _containers(line: str) -> Tuple[str, int, bool]:
    """`line` with a tab as the spaces to the next multiple of four, every
    other whitespace character as a space and casefolded, less its leading
    spaces, blockquote markers and list markers (_prefixes) and its
    surrounding spaces; with the number of blockquote markers and whether a
    list marker is among them."""
    line = re.sub(r"\s", " ", line.expandtabs(4)).casefold()
    pos, quotes, listed = _prefixes(line)
    return line[pos:].strip(), quotes, listed


def _breaks(written: str) -> Tuple[bool, bool, bool, bool, bool]:
    """Whether the line `written` (tabs expanded) is blank, a thematic break
    and a setext underline, as GitHub reads them outside a list item, and a
    loose break and a loose underline:
    - blank: only spaces after its container prefixes (_prefixes);
    - a thematic break: three or more *, - or _ of one kind, with only
      spaces between and after them and at most three before them, after
      its blockquote markers or after a list marker, since a list item may
      hold one; so `- - -` and `* * *` are breaks, not list markers;
    - an underline: a run of = or of - after its container prefixes, none of
      them a list marker, with at most three spaces before it and only
      spaces after it;
    - a loose break or a loose underline: the same with any number of
      spaces before it. A list item's content starts further right, so
      `    ---` under `- text` is an underline inside the item.
    It reads the prefixes once and the line from its end once, so it runs
    in linear time."""
    bounds, listed = [0], False  # where each container prefix ends
    match = _CONTAINER_RE.match(written)
    while match:
        listed = listed or not match.group(1)
        bounds.append(match.end())
        match = _CONTAINER_RE.match(written, match.end())
    rest = written[bounds[-1]:]
    marks = rest.strip(" ")
    loose_underline = not listed and _UNDERLINE_RE.fullmatch(marks) is not None
    underline = loose_underline and len(rest) - len(rest.lstrip(" ")) <= 3
    rule = loose_rule = False
    if marks[-1:] in ("*", "-", "_"):
        # A break starts at the first prefix end in the tail of the line that
        # holds only that mark and spaces.
        mark, start = marks[-1], len(written)
        while start and written[start - 1] in (mark, " "):
            start -= 1
        at = next((bound for bound in bounds if bound >= start), None)
        if at is not None:
            tail = written[at:]
            loose_rule = tail.count(mark) >= 3
            rule = loose_rule and len(tail) - len(tail.lstrip(" ")) <= 3
    return not marks, rule, underline, loose_rule, loose_underline


def _short_reference(match: "re.Match[str]") -> str:
    """A decimal reference (_DECIMAL_REF_RE) with its value unchanged and at
    most seven digits: without its leading zeros, and as 65533 (U+FFFD)
    when more than seven are left, a value above U+10FFFF, which
    html.unescape decodes as U+FFFD."""
    digits = match.group(1).lstrip("0") or "0"
    return "&#" + (digits if len(digits) <= 7 else "65533")


def _unescape(text: str) -> str:
    """`text` with its character references decoded as html.unescape decodes
    them, but no decimal reference reaches its int() with more than seven
    digits (_short_reference): int() refuses more than 4300."""
    return html.unescape(_DECIMAL_REF_RE.sub(_short_reference, text))


def _read_line(raw: str) -> _Line:
    """Read `raw` normalised (_flat, then _containers), and once more as
    GitHub shows it for `shown`: its character references decoded first
    (_unescape, so &#101; is an e and &shy; a format character), then
    normalised with each backslash that escapes ASCII punctuation dropped.
    Whether it is blank, a thematic break or an underline, strictly or
    loosely, is read as written, as on GitHub (_breaks): a line of format
    characters, Hangul fillers or other spaces, whose `text` is empty, is
    not blank."""
    text, quotes, listed = _containers(_flat(raw))
    shown = _containers(_ESCAPE_RE.sub(r"\1", _flat(_unescape(raw))))[0]
    return _Line(raw, text, shown, quotes, listed, *_breaks(raw.expandtabs(4)))


def _east_asian(ch: str) -> bool:
    """True when the letter `ch` is of an East Asian script: its name starts
    with one of _EAST_ASIAN, or it is the masu mark (U+303C), whose name
    names no script."""
    return ch == "\N{MASU MARK}" or (not ch.isascii()
                                     and unicodedata.name(ch, "").startswith(_EAST_ASIAN))


def _letters(text: str) -> str:
    """The letters of `text`, without accents (NFKD) and run together, as
    _letters_name reads them: an ASCII letter as itself and any other letter
    as ?, a possible look-alike of any letter, except that a letter of an
    East Asian script (_east_asian) is ? only when the letter before or
    after it is of another script, and is dropped otherwise. So a run of
    East Asian letters alone adds nothing."""
    seq = [ch for ch in unicodedata.normalize("NFKD", text) if ch.isalpha()]
    east = [_east_asian(ch) for ch in seq]
    out: List[str] = []
    for i, ch in enumerate(seq):
        if not east[i]:
            out.append(ch if ch.isascii() else "?")
        elif (i and not east[i - 1]) or (i + 1 < len(seq) and not east[i + 1]):
            out.append("?")
    return "".join(out)


def _letters_name(text: str) -> bool:
    """True when the letters of `text` (_letters) hold "owner" and
    "feedback", where any number of ? may also stand between two letters of
    a word."""
    letters = _letters(text)
    return bool(_OWNER_RE.search(letters) and _FEEDBACK_RE.search(letters))


def _names_owner_feedback(text: str) -> bool:
    """True when `text` names owner and feedback (_letters_name) without
    its http and https URLs (_URL_RE: each from http:// or https:// to the
    next space, bracket or character outside printable ASCII): read without
    its HTML tags, or with each < and > as a space, so the words of a tag
    count."""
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
    to the next --> (so <!--> and <!---> are whole comments) or to the end,
    and the text before a --> that no <!-- on the line opens (a comment's
    end)."""
    parts: List[str] = []
    end, start = text.find("-->"), text.find("<!--")
    pos = end + 3 if end != -1 and (start == -1 or end < start) else 0
    while True:
        start = text.find("<!--", pos)
        if start == -1:
            parts.append(text[pos:])
            break
        parts.append(text[pos:start])
        end = text.find("-->", start + 2)
        if end == -1:
            break
        pos = end + 3
    return "".join(parts)


def _views(text: str) -> Tuple[str, str]:
    """The two readings of `text` _owner_heading checks, each less the
    container prefixes it then starts with (_containers): with the markers
    of its HTML comments as spaces, so a comment's words count, and as
    GitHub shows it (_shown)."""
    return _containers(_COMMENT_MARK_RE.sub(" ", text))[0], _containers(_shown(text))[0]


def _html_span_end(text: str, pos: int) -> Tuple[int, int]:
    """Where an HTML span whose opening tag ends at `pos` stops, and where
    its closing tag ends: at the first closing tag that comes after a
    letter or a digit outside tags; (-1, -1) when there is none."""
    seen = False
    for tag in _TAG_RE.finditer(text, pos):
        seen = seen or any(ch.isalnum() for ch in text[pos:tag.start()])
        if seen and tag.group().startswith("</"):
            return tag.start(), tag.end()
        pos = tag.end()
    return -1, -1


def _span_text(text: str) -> str:
    """The text of the spans `text` starts with, one after another with only
    spaces between them, and of the word after them (_word_end), run
    together; "" when it starts with none. A span runs from an emphasis run
    (* to ***, _ to ___) to the next identical run, where an _ run that a
    letter or a digit follows is inside a word and does not count, or from
    an HTML tag (< and a letter, so not a comment) to the first closing tag
    after its text (_html_span_end); when there is none, to the end."""
    parts: List[str] = []
    pos = 0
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
            opening = _TAG_RE.match(text, match.start())
            start = match.start()
            stop, after = _html_span_end(text, opening.end() if opening else match.end())
        if stop == -1:
            return " ".join(parts + [text[start:]])
        parts.append(text[start:stop])
        pos = _SPACES_RE.match(text, after).end()
        match = _SPAN_START_RE.match(text, pos)
    if parts:
        rest = text[pos:]
        word = _WORD_RE.match(rest, _word_end(rest, 0))
        if word:
            parts.append(word.group())
    return " ".join(parts)


def _separator(text: str, i: int) -> bool:
    """True when text[i] is a separator: a punctuation mark or a symbol
    (Unicode category P or S), but not an apostrophe, nor a hyphen
    (_HYPHENS) between two letters; any other dash separates, also between
    two letters. A character that looks like a punctuation mark
    (_LOOK_ALIKES) separates too, a letter among them."""
    ch = text[i]
    if ch in _LOOK_ALIKES:
        return True
    if unicodedata.category(ch)[0] not in "PS" or ch in _APOSTROPHES:
        return False
    return not (ch in _HYPHENS and 0 < i < len(text) - 1
                and text[i - 1].isalpha() and text[i + 1].isalpha())


def _label_names(bare: str) -> bool:
    """True when the text of `bare` before a separator (_separator) has at
    most six words (_word_end) and names owner and feedback. Separators
    count as written, also inside a URL: only the names test drops URLs.
    Only the last separator in reach is tried: a longer text names whatever
    a shorter one does, also when the shorter one ends inside a URL, since
    it then still starts with that URL's http."""
    for i in range(min(_word_end(bare, 6), len(bare) - 1), -1, -1):
        if _separator(bare, i):
            return _names_owner_feedback(bare[:i])
    return False


def _wrapped(text: str) -> bool:
    """True when the whole of `text`, less a colon after it, is one span of
    emphasis (* to ***, _ to ___)."""
    if text.endswith(":"):
        text = text[:-1].rstrip()
    match = _EMPHASIS_WRAP_RE.fullmatch(text)
    return bool(match and match.group(2).strip() and match.group(1) not in match.group(2))


def _heading_form(text: str) -> bool:
    """True when a line, from its text after the container prefixes, is in
    a heading form; setext headings are found elsewhere. That is an ATX
    heading, a line holding an HTML heading tag, a line wrapped in emphasis,
    or one of at most six words that ends with a colon once its emphasis
    markers are gone (a label)."""
    if _ATX_RE.match(text) or _HTML_HEADING_RE.search(text):
        return True
    words = text.replace("*", "").replace("_", "").split()
    return _wrapped(text) or bool(words and words[-1].endswith(":") and len(words) <= 6
                                  and any(ch.isalnum() for word in words for ch in word))


def _lead_in(text: str) -> bool:
    """True when this text (one of _views) starts with a lead-in that names
    owner and feedback:
    - a run of # whose first six words after it, without their markup,
      name them (a # lead-in);
    - leading spans that, read with the word after them, name them (a span
      lead-in, _span_text);
    - text before a separator that names them (a label lead-in,
      _label_names, with or without its tags)."""
    hashes = _HASHES_RE.match(text)
    if hashes and any(_names_owner_feedback(bare[:_word_end(bare, 6)])
                      for bare in _bares(text[hashes.end():])):
        return True
    return (_names_owner_feedback(_span_text(text))
            or any(_label_names(bare) for bare in _bares(text)))


def _view_names(text: str) -> bool:
    """True when this text (one of _views) is an owner-feedback heading: a
    line in a heading form (_heading_form) that names owner and feedback, a
    line of at most six words once its tags and emphasis markers are gone
    that names them, whatever its markup, or a line that starts with a
    lead-in that names them (_lead_in). Any other line, such as a longer
    one that names them only after its lead-in, is prose."""
    if _heading_form(text) and _names_owner_feedback(text):
        return True
    bare = _bares(text)[0]
    return (_word_end(bare, 6) == len(bare) and _names_owner_feedback(text)) or _lead_in(text)


def _owner_heading(text: str) -> bool:
    """True when either view of this text (_views) is an owner-feedback
    heading (_view_names)."""
    return any(map(_view_names, _views(text)))


def _paragraph_starts(lines: List[_Line]) -> List[Optional[int]]:
    """For each line, the first line of its paragraph, or None for a line in
    none, as GitHub reads them. A line is in none when it is:
    - blank, a thematic break, or an underline at the blockquote depth of
      the paragraph it follows, each as written (_breaks): only spaces and
      tabs after the container prefixes; three or more *, - or _ of one
      kind with only spaces and tabs between them; a run of = or of -;
    - an ATX heading or a code fence's own line.
    Any other line is text, such as *, **, __ or -=, a line of invisible
    characters or no-break spaces, or a run of = or of - that follows no
    paragraph line at its depth. A text line continues the paragraph of the
    line before it unless it is a list item or quoted deeper than that
    paragraph's first line; one quoted less deeply continues it (a lazy
    continuation line)."""
    starts: List[Optional[int]] = []
    for i, line in enumerate(lines):
        first = starts[i - 1] if i else None
        depth = None if first is None else lines[first].quotes
        if (line.blank or line.rule or (line.underline and line.quotes == depth)
                or _ATX_RE.match(line.text) or _FENCE_RE.fullmatch(line.text)):
            starts.append(None)
        elif first is not None and not line.listed and line.quotes <= depth:
            starts.append(first)
        else:
            starts.append(i)
    return starts


def _count_words(text: str) -> int:
    """The number of words of `text`, as _word_end counts them."""
    return sum(1 for word in text.split() if any(ch.isalnum() for ch in word))


def _window_words(text: str) -> int:
    """The words of `text` (_count_words) as a window counts them: without
    its tags and emphasis markers (_bares), so a line of empty tags adds
    none."""
    return _count_words(_bares(text)[0])


def _openings(text: str) -> Tuple[bool, bool, bool]:
    """The kinds of lead-in a line without words (_window_words) may still
    open, from either view of it (_views): one that starts with a # run, one
    that starts with a * or _ run, and a tag or a comment (a view starts
    with <, or the line holds a letter or a digit, which only a tag or a
    comment can hold)."""
    views = _views(text)
    return (any(view.startswith("#") for view in views),
            any(view.startswith(("*", "_")) for view in views),
            any(view.startswith("<") for view in views) or any(ch.isalnum() for ch in text))


def _paragraph_windows(lines: List[_Line], words: List[Tuple[int, int]], first: int,
                       last: int) -> Dict[int, Set[str]]:
    """The windows of the paragraph from line `first` to line `last`, by
    the later line each starts at: that line joined with the lines after it
    until they hold seven words, once as written and once as GitHub shows
    it (`words` holds each line's _window_words in both readings). A line
    that adds no words costs nothing. Such a line starts a window only when
    it may open a lead-in of some kind (_openings) and no line between it
    and the next line with words may open one of that kind, so a run of
    such lines is joined only into the windows that reach it, and a line of
    one kind does not hide one of another kind above it. A window with no
    line after its first is left out: that line is read alone already. In
    each reading the end line only moves down as the start line does (a
    two-pointer), and each line is joined into at most twenty-eight
    windows: seven that start at a line with words and three above each of
    those."""
    windows: Dict[int, Set[str]] = {}
    for k, name in enumerate(("text", "shown")):
        end, total = first, words[first][k]  # total: the words of lines i to end
        # of each kind, the last line since the last words that may open one
        openers: List[Optional[int]] = [None, None, None]
        for i in range(first + 1, last + 1):
            total -= words[i - 1][k]
            if end < i:
                end, total = i, words[i][k]
            while total < 7 and end < last:
                end += 1
                total += words[end][k]
            if not words[i][k]:
                for kind, opens in enumerate(_openings(getattr(lines[i], name))):
                    if opens:
                        openers[kind] = i
                continue
            for start in {i, *openers}:
                if start is not None and end > start:
                    windows.setdefault(start, set()).add(
                        " ".join(getattr(line, name) for line in lines[start:end + 1]))
            openers = [None, None, None]
    return windows


def _ends(starts: List[Optional[int]]) -> Dict[int, int]:
    """For each first line in `starts`, the last line that has it."""
    ends: Dict[int, int] = {}
    for i in range(len(starts) - 1, -1, -1):
        if starts[i] is not None:
            ends.setdefault(starts[i], i)
    return ends


def _pieces(lines: List[_Line], starts: List[Optional[int]]) -> List[Optional[int]]:
    """The paragraphs of `starts` split at each line whose text is empty,
    such as a line of invisible characters or no-break spaces, at each
    loose break and at each loose underline at the blockquote depth of the
    paragraph's first line (_breaks): for each line, the first line of its
    piece, or None for such a line and a line in no paragraph. These are the
    paragraphs as read before such a line continued one, as a reader who
    takes it for a blank line reads them, and as GitHub reads them inside a
    list item, whose content starts further right."""
    pieces: List[Optional[int]] = []
    for i, line in enumerate(lines):
        first = starts[i]
        if (first is None or not line.text or line.loose_rule
                or (line.loose_underline and line.quotes == lines[first].quotes)):
            pieces.append(None)
        elif i and pieces[i - 1] is not None and starts[i - 1] == first:
            pieces.append(pieces[i - 1])
        else:
            pieces.append(i)
    return pieces


def _paragraph_heading(lines: List[_Line], first: int, last: int) -> bool:
    """True when the lines `first` to `last`, as a paragraph, are an
    owner-feedback heading: read as one line (their line breaks as spaces)
    when there are several, or over an underline (the line after them a
    setext underline at the blockquote depth of the first, also a loose
    one, as inside a list item, _breaks), in either reading."""
    paragraph = lines[first:last + 1]
    texts = {" ".join(each.text for each in paragraph),
             " ".join(each.shown for each in paragraph)}
    under = lines[last + 1] if last + 1 < len(lines) else None
    return bool((last > first and any(map(_owner_heading, texts)))
                or (under is not None and under.loose_underline
                    and under.quotes == lines[first].quotes
                    and any(_names_owner_feedback(view) for text in texts for view in _views(text))))


def _owner_start(lines: List[_Line], starts: List[Optional[int]]) -> Optional[int]:
    """The first line of the first owner-feedback heading, or None. A
    heading is:
    - a line, inside a code fence too, or a part of one between line
      separators that Markdown does not break at (such as U+2028);
    - a paragraph read as one line (its line breaks as spaces), or a
      paragraph over an underline, starting at the paragraph's first line
      (_paragraph_heading); and the same for each piece of a paragraph
      between lines whose text is empty, loose breaks and loose underlines
      (_pieces), starting at the piece's first line;
    - a lead-in (_lead_in) that starts at a later line of a paragraph, read
      with the lines after it until they hold seven words
      (_paragraph_windows).
    Each is read twice, as written (`text`) and as GitHub shows it
    (`shown`), and is a heading when either reading is one. A window's text
    is read once, each line is joined into at most twenty-eight windows in
    each reading, and each line is in one paragraph and one piece, so this
    stays linear."""
    ends = _ends(starts)
    pieces = _pieces(lines, starts)
    piece_ends = _ends(pieces)
    words = [(_window_words(line.text), _window_words(line.shown)) for line in lines]
    windows: Dict[int, Set[str]] = {}
    read: Set[str] = set()  # the window texts read so far, none a heading
    for i, line in enumerate(lines):
        parts = line.raw.splitlines()
        reads = [line] + ([_read_line(part) for part in parts] if len(parts) > 1 else [])
        if any(_owner_heading(text) for each in reads for text in {each.text, each.shown}):
            return i
        first = starts[i]
        if first is None:
            continue
        last = ends[first]
        if first == i:
            windows = _paragraph_windows(lines, words, i, last)
            if _paragraph_heading(lines, i, last):
                return i
        else:
            texts = windows.get(i, set()) - read
            if any(_lead_in(view) for text in texts for view in _views(text)):
                return i
            read |= texts
        if (pieces[i] == i and (first, last) != (i, piece_ends[i])
                and _paragraph_heading(lines, i, piece_ends[i])):
            return i
    return None


def _section_text(raws: List[str]) -> str:
    """The lines `raws` as written, each right-stripped, runs of blank
    lines as one and no blank line around them, joined by \\n. A line of
    other whitespace (such as U+00A0 or U+3000) is no blank line, as it is
    none to _read_line: it is kept with only its spaces and tabs stripped
    from its end."""
    out: List[str] = []
    for raw in raws:
        line = raw.rstrip() or raw.rstrip(" \t")
        if line or (out and out[-1]):
            out.append(line)
    while out and not out[-1]:
        out.pop()
    return "\n".join(out)


def owner_feedback_tail(body: str) -> Optional[str]:
    """The tail of `body`: its lines from the first line of its first
    owner-feedback heading (_owner_start) to its end, as _section_text gives
    them, or None when it has no such heading. Lines end where Markdown ends
    them: at \\n, \\r\\n or a lone \\r."""
    raws = _LINE_BREAK_RE.split(body)
    lines = [_read_line(raw) for raw in raws]
    first = _owner_start(lines, _paragraph_starts(lines))
    return None if first is None else _section_text(raws[first:])


def issue_owner_feedback_tail(issue_body: Optional[str]) -> Optional[str]:
    """The tail (owner_feedback_tail) of the issue an update or a rereview
    starts from, whose key line does not count: what the draft's body must
    end with, and the session's input.json owner_feedback_tail."""
    return owner_feedback_tail(review.strip_key(issue_body or ""))


def owner_feedback_refusal(kind: str, body: str, issue_body: Optional[str]) -> Optional[str]:
    """Why a draft's `body` must not be written, for the owner's feedback,
    or None. Only the owner writes it, and a rereview takes its
    instructions from it, so a draft never adds, changes or drops any of
    it: a create's body has no owner-feedback heading, and an update's or a
    rereview's has the tail of the issue it was given
    (issue_owner_feedback_tail), or none when that issue has none. Every
    change goes above the issue's first such heading."""
    tail = owner_feedback_tail(body)
    if kind == "create":
        return "the body has an Owner feedback heading" if tail is not None else None
    if tail != issue_owner_feedback_tail(issue_body):
        return "the body does not keep the issue's text from its first Owner feedback heading on"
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
        ci_logs = self._ci_logs(action, workdir)
        try:
            token = session.mint_token(self.deps.runner, cfg.session_app, action.repo,
                                       session.SESSION_PERMISSIONS)
            # The tail the draft is compared with, from the same snapshot.
            # Its characters go in as they are, not as \u escapes, so the
            # session can copy it verbatim.
            tail = issue_owner_feedback_tail(snapshot[1]) if snapshot is not None else None
            with open(os.path.join(workdir, "input.json"), "w", encoding="utf-8") as fh:
                json.dump(proposals.session_input(action, public=public, dependabot_prs=dependabot,
                                                  code_dir=code_dir, owner_feedback_tail=tail,
                                                  ci_logs=ci_logs),
                          fh, indent=1, ensure_ascii=False)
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

    def _ci_logs(self, action: proposals.Action, workdir: str) -> Dict[str, proposals.CiLog]:
        """The failed run log of each CI finding of the action, read with the
        host's gh and written, cleaned, to ci-log-<i>.txt in the session's
        work directory (which is purged with it before any public session).
        gh's own copy of the run's log archive goes to a directory of the
        run, outside the session's, removed right after the read. A log that
        cannot be read or written is left out with a warning: the session
        then drafts from the finding alone."""
        logs: Dict[str, proposals.CiLog] = {}
        secrets = slack.registered_secrets()
        for i, f in enumerate(f for f in action.findings if f.kind == "ci"):
            run = cilog.run_id(action.repo, f.url or "")
            if run is None:
                continue
            path = os.path.join(workdir, "ci-log-%d.txt" % i)
            cache = None
            try:
                cache = tempfile.mkdtemp(prefix="gh-cache-", dir=self.work)
                text = cilog.clean(self.gh.failed_log(action.repo, run, cache), secrets)
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(text)
            except (GhError, OSError) as exc:
                logger.warning("cannot read the failed log of %s run %d; the session drafts "
                               "without it: %s", action.repo, run, error_text(exc))
                continue
            finally:
                if cache is not None:
                    shutil.rmtree(cache, ignore_errors=True)
            logs[f.key] = proposals.CiLog(path, cilog.excerpt(text))
        return logs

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
            exited = panel.exit_status not in (None, 0)
            logger.warning("%s %s: the review panel had %d of %d answers needed%s; nothing written",
                           action.kind, guard.mask_tokens(action.key), panel.responded,
                           panel.min_responders,
                           " (llm-team exited %d)" % panel.exit_status if exited else "")
            if exited:
                return self._failed(action, "unavailable-exit", title,
                                    responded=panel.responded, needed=panel.min_responders,
                                    status=panel.exit_status)
            return self._failed(action, "unavailable", title, responded=panel.responded,
                                needed=panel.min_responders)
        detail = ""
        if verdict.detail:
            # mask first, then cut: a cut could split a token the mask would catch
            detail = ": " + guard.mask_tokens(verdict.detail)[:DETAIL_LOG_MAX]
        logger.warning("%s %s: the review files are not usable (%s%s); nothing written",
                       action.kind, guard.mask_tokens(action.key), verdict.reason, detail)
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
