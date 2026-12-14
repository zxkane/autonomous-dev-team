"""The failed run log that a CI finding's proposal session and panel read.

A CI finding names the latest failed run of a workflow on main. Before its
proposal session starts, the program reads that run's failed jobs with the
host's gh (`gh run view --log-failed`). The session gets the whole log,
cleaned, as a file in its work directory; the panel, whose members see no
files, gets an excerpt in its evidence: the lines that end in an error, each
with the lines before it from the same job.

`gh run view --log-failed` prints one line per log line:
"<job>\\t<step>\\t<timestamp> <text>". gh often cannot match a line to its
step and prints UNKNOWN STEP; the excerpt leaves that name out.
"""
import re
from typing import List, Optional, Sequence, Tuple

from inspector import guard

# Characters of a cleaned log that a session gets: its end, when it is longer.
LOG_FILE_MAX = 2_000_000
CUT_NOTE = "(the start of this log was cut)\n"
# The excerpt: at most this many log lines and characters, each line at most
# LINE_MAX characters, an error line with up to ERROR_CONTEXT lines before it.
EXCERPT_LINES = 120
EXCERPT_CHARS = 8000
ERROR_CONTEXT = 30
LINE_MAX = 300
ERROR_MARK = "##[error]"
UNKNOWN_STEP = "UNKNOWN STEP"
GAP = "…"

_RUN_URL_RE = re.compile(r"https://github\.com/([^/\s]+/[^/\s]+)/actions/runs/(\d+)"
                         r"(?:/attempts/\d+)?/?")
_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]"          # CSI: colours, cursor moves
                        r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC: titles, links
                        r"|\x1b[@-Z\\-_]")                   # other two-character escapes
_CONTROL_RE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\ufeff]")
# gh prints a log's control characters in caret notation, so a colour reads
# "^[[0;32m". Only colours and erase-in-line go: other forms could be text.
_CARET_ESCAPE_RE = re.compile(r"\^\[\[[0-9;]*[mK]")
_STAMP_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?")


def run_id(repo: str, url: str) -> Optional[int]:
    """The run ID in a run URL of `repo` (https://github.com/<repo>/actions/runs/<id>),
    or None for any other URL."""
    m = _RUN_URL_RE.fullmatch(url or "")
    if m is None or m.group(1).lower() != repo.lower():
        return None
    return int(m.group(2))


def clean(raw: str, secrets: Sequence[str] = ()) -> str:
    """`raw` without terminal escape sequences and control characters (tabs and
    newlines stay) and without the colours gh prints in caret notation, with
    every GitHub token, credential shape and secret value masked
    (guard.mask_tokens), and cut to its last LOG_FILE_MAX characters, from the
    start of a line, after CUT_NOTE."""
    text = _CARET_ESCAPE_RE.sub("", _CONTROL_RE.sub("", _ESCAPE_RE.sub("", raw)))
    text = guard.mask_tokens(text, secrets)
    if len(text) > LOG_FILE_MAX:
        tail = text[len(text) - (LOG_FILE_MAX - len(CUT_NOTE)):]
        text = CUT_NOTE + tail[tail.find("\n") + 1:]
    return text


def _rows(text: str) -> List[Tuple[str, str, str]]:
    """(job, step, text) per non-blank line; job and step are "" for a line
    without the gh prefix, and step is "" for UNKNOWN STEP."""
    rows = []
    for raw in text.split("\n"):
        parts = raw.split("\t", 2)
        if len(parts) == 3 and _STAMP_RE.match(parts[2]):
            job, step, rest = parts[0].strip(), parts[1].strip(), _STAMP_RE.sub("", parts[2], 1)
        else:
            job, step, rest = "", "", raw
        rest = rest.replace("\t", " ").rstrip()
        if not rest.strip():
            continue
        rows.append((job, "" if step == UNKNOWN_STEP else step, rest[:LINE_MAX]))
    return rows


def _render(rows, picked: List[int]) -> str:
    out: List[str] = []
    head, prev = None, None
    for i in picked:
        job, step, text = rows[i]
        if prev is not None and i != prev + 1:
            out.append(GAP)
        if (job, step) != head:
            if job or step:
                out.append(("== " + " / ".join(x for x in (job, step) if x))[:LINE_MAX])
            head = (job, step)
        out.append(text)
        prev = i
    return "\n".join(out)


def excerpt(text: str) -> str:
    """The lines of a failed run's log that show why it failed: every error
    line (ERROR_MARK) with up to ERROR_CONTEXT lines before it from its own
    job, the last errors first, at most EXCERPT_LINES lines; without an error
    line, the last EXCERPT_LINES lines. Timestamps go, a job's lines follow an
    "== <job>" line (with " / <step>" when gh names it), and "…" marks lines
    left out between two shown ones. At most EXCERPT_CHARS characters: lines
    are dropped from the start until it fits."""
    rows = _rows(text)
    if not rows:
        return ""
    errors = [i for i, row in enumerate(rows) if ERROR_MARK in row[2]]
    if errors:
        keep = set()
        for i in reversed(errors):
            j = i
            while (j >= 0 and i - j <= ERROR_CONTEXT and rows[j][0] == rows[i][0]
                   and len(keep) < EXCERPT_LINES):
                keep.add(j)
                j -= 1
            if len(keep) >= EXCERPT_LINES:
                break
        picked = sorted(keep)
    else:
        picked = list(range(max(0, len(rows) - EXCERPT_LINES), len(rows)))
    out = _render(rows, picked)
    while len(out) > EXCERPT_CHARS and len(picked) > 1:
        picked = picked[1:]
        out = _render(rows, picked)
    return out[-EXCERPT_CHARS:]
