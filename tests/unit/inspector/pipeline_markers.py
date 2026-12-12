"""What the pipeline writes and reads as its own records, from its sources
under skills/, for the reserved-marker drift tests (P7)."""
import os
import re

from inspector import guard

SKILLS = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(guard.__file__)),
                                       os.pardir, os.pardir, os.pardir))
# The inspector's own package, which the comment-body predicates leave out.
INSPECTOR = os.path.join("autonomous-dispatcher", "scripts", "inspector") + os.sep
# Sessions must write these two: the proposal's key and its review record.
EXEMPT = frozenset({"inspector-key", "inspector-review"})
# An HTML comment marker as written on one line: a name right after the
# opening, then a colon or a key=value.
WRITTEN_MARKER = re.compile(
    r"<!--[ \t]*([A-Za-z][A-Za-z0-9_.-]*)(?:[ \t]*:|[ \t]+[A-Za-z_][A-Za-z0-9_]*=)")
# A record token a script assigns to a *marker variable: marker="name:...
RECORD_TOKEN = re.compile(r"\b[A-Za-z_]*marker[A-Za-z_]*=[\"']([A-Za-z][A-Za-z0-9_-]*:)")
# The causes from which lib-dispatch.sh builds its ${cause}-non-actionable: token.
RECOVERY_CAUSE = re.compile(r"\b_recovery_cause=\"([A-Za-z0-9-]+)\"")
_WITH_REPORT = "read only in a comment that also carries Agent Session Report, which is reserved"
# Phrases that the scripts' comment-body predicates read but that stay writable,
# each with the reason no session write can set off its reader (P7 addendum).
UNRESERVED_PHRASES = {
    "#": "an issue reference in pull request bodies, which sessions cannot write",
    "Exit code: 0": _WITH_REPORT,
    "Exit code: 137": _WITH_REPORT,
    "Exit code: 143": _WITH_REPORT,
    "Mode: startup-failure": "only excludes a comment that also carries Dev Session ID:, "
                             "which is reserved",
    "Preview": "a preview URL in pull request comments, which sessions cannot write",
}
# Text that a predicate leaves to run time: a shell or jq variable.
RUNTIME = "\x00"
# A predicate on a comment's body: .body, as is or with a // "" default, piped
# into test, contains or startswith with a string literal, directly or inside
# select. ascii_downcase or ascii_upcase in between makes it case-blind.
_BODY_CALL = re.compile(
    r"\.body\??(?:\s*//\s*\\?\"\\?\")?\)?\s*\|\s*(ascii_(?:down|up)case\s*\|\s*)?"
    r"(?:select\(\s*)?\(*\s*(test|contains|startswith)\(\s*(?=\\?\")")
# A call that and or or joins to the one before it, as in
# (.body // "") | select((test("a") or test("b")) | not).
_CHAINED_CALL = re.compile(
    r"\s*\)*\s*(?:\|\s*not\s*\)*\s*)?(?:and|or)\b\s*\(*\s*(?:\.body\??\s*\|\s*)?"
    r"(test|contains|startswith)\(\s*(?=\\?\")")
_FLAGS = re.compile(r"\s*;\s*\\?\"([a-z]*)\\?\"")
_JSON_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_META = ".^$*+?()[]{}|\\" + RUNTIME
# A character's quantifier that lets it be left out or repeated.
_QUANTIFIER = re.compile(r"[*?]|\{\d+(?:,\d*)?\}")
# A group of plain literal choices, as in (PASSED|findings), with no quantifier.
_PLAIN = r"[^().\[\]{}^$*+?\\|\x00]+"
_PLAIN_GROUP = re.compile(r"\((?:\?:)?(%s(?:\|%s)+)\)(?![*+?{])" % (_PLAIN, _PLAIN))


def sources():
    """(path under skills/, text) for every file under skills/ but bytecode."""
    for base, dirs, names in os.walk(SKILLS):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in sorted(names):
            if name.endswith(".pyc"):
                continue
            path = os.path.join(base, name)
            with open(path, encoding="utf-8", errors="replace") as fh:
                yield os.path.relpath(path, SKILLS), fh.read()


def _where(rel, text, at):
    return "%s:%d" % (rel, text.count("\n", 0, at) + 1)


def written_markers():
    """{name: [(where, the marker as written up to its colon or key)]}."""
    found = {}
    for rel, text in sources():
        for m in WRITTEN_MARKER.finditer(text):
            found.setdefault(m.group(1), []).append((_where(rel, text, m.start()), m.group(0)))
    return found


def record_tokens():
    """{token: [where]} for the record tokens the scripts assign to *marker variables."""
    found = {}
    for rel, text in sources():
        if rel.endswith(".sh"):
            for m in RECORD_TOKEN.finditer(text):
                found.setdefault(m.group(1), []).append(_where(rel, text, m.start()))
    return found


def recovery_causes():
    return {cause for rel, text in sources() if rel.endswith(".sh")
            for cause in RECOVERY_CAUSE.findall(text)}


def reserved(text):
    """Whether a gh write carrying text is refused for a reserved marker."""
    return any(marker in text for marker in guard.RESERVED_MARKERS)


def marker_name(entry):
    """The marker name a reserved entry stands for: review-verdict for
    review-verdict:, knowledge for <!-- knowledge:, bot-review-wait for
    bot-review-wait sha=. Other entries lose only a trailing colon."""
    return re.sub(r"^<!-- |:$| sha=$", "", entry)


def read_phrases():
    """[(where, phrase, covered)] of phrases_in for the shell scripts under
    skills/, the inspector package left out."""
    found = []
    for rel, text in sources():
        if rel.endswith(".sh") and not rel.startswith(INSPECTOR):
            found.extend((_where(rel, text, at), phrase, covered)
                         for at, phrase, covered in phrases_in(text))
    return found


def phrases_in(text):
    """[(offset, phrase, covered)] for each choice of the comment-body
    predicates of shell text that needs literal text. The phrase is the first
    piece of that text: the literal prefix up to the first metacharacter when
    the choice starts with text. covered says whether a reserved entry is in
    one of its pieces, which never holds for a case-blind predicate."""
    found = []
    for at, call, nocase, pattern in predicates_in(text):
        for runs in choices(call, pattern):
            if runs:
                found.append((at, runs[0], not nocase and any(reserved(run) for run in runs)))
    return found


def predicates_in(text):
    """[(offset, call, case-blind, pattern)] for each comment-body predicate of
    shell text with a string literal, outside comment lines; RUNTIME stands for
    each variable in the pattern."""
    found = {}
    for m in _BODY_CALL.finditer(text):
        line = text[text.rfind("\n", 0, m.start()) + 1:m.start()]
        if line.lstrip().startswith("#"):
            continue
        call, at, nocase = m.group(2), m.end(), bool(m.group(1))
        while True:
            pattern, end = _string_argument(text, at)
            flags = _FLAGS.match(text, end)
            if flags:
                end = flags.end()
            case_blind = nocase or bool(flags and "i" in flags.group(1)) or "(?i)" in pattern
            found.setdefault(at, (call, case_blind, pattern))
            chained = _CHAINED_CALL.match(text, end)
            if not chained:
                break
            call, at, nocase = chained.group(1), chained.end(), False
    return [(at,) + found[at] for at in sorted(found)]


def _string_argument(text, at):
    """(content, end) of the jq string literal that opens at text[at] with ", or
    inside a bash double-quoted string with \\"; end is the offset after its
    closing quote."""
    shell = text.startswith('\\"', at)
    chars = _jq_chars(text, at + (2 if shell else 1), shell)
    out, end = [], len(text)
    for c, end in chars:
        if c == '"':
            break
        if c == "\\":
            c, end = next(chars, ("", end))
            if c == "(":  # jq's string interpolation
                depth = 1
                for c, end in chars:
                    depth += {"(": 1, ")": -1}.get(c, 0)
                    if depth == 0:
                        break
                c = RUNTIME
            else:
                c = _JSON_ESCAPES.get(c, c)
        out.append(c)
    return "".join(out), end


def _jq_chars(text, i, shell):
    """(character, offset after it) for text from i on as jq receives it. In a
    bash double-quoted string (shell), bash first drops its escapes and expands
    variables, each given as RUNTIME, and the string ends at a bare quote."""
    while i < len(text):
        c, nxt = text[i], text[i + 1:i + 2]
        if shell and c == "\\" and nxt in ('"', "\\", "$", "`", "\n"):
            i += 2
            if nxt != "\n":
                yield nxt, i
            continue
        if shell and c == '"':
            return
        if shell and c == "$" and re.match(r"[A-Za-z_{(]", nxt):
            i = _expansion_end(text, i)
            yield RUNTIME, i
            continue
        i += 1
        yield c, i


def _expansion_end(text, i):
    """The offset after the bash expansion that starts at text[i] == "$"."""
    opening = text[i + 1]
    if opening not in "{(":
        return re.match(r"\$[A-Za-z0-9_]*", text[i:]).end() + i
    closing = "}" if opening == "{" else ")"
    depth, j = 0, i + 1
    while j < len(text):
        depth += {opening: 1, closing: -1}.get(text[j], 0)
        j += 1
        if depth == 0:
            break
    return j


def choices(call, pattern):
    """The pieces of literal text that each choice of a predicate needs: one
    choice for a contains or startswith literal, and one for each top-level
    alternative of a test pattern, its plain groups of literal choices expanded."""
    if call != "test":
        return [[run for run in pattern.split(RUNTIME) if run]]
    return [_literal_runs(choice) for alt in _alternatives(pattern) for choice in _expand(alt)]


def _alternatives(p):
    """The top-level alternatives of the regular expression p."""
    parts, start, j = [], 0, 0
    while j < len(p):
        if p[j] == "\\":
            j += 2
        elif p[j] == "[":
            j = _class_end(p, j)
        elif p[j] == "(":
            j = _group_end(p, j)
        elif p[j] == "|":
            parts.append(p[start:j])
            j += 1
            start = j
        else:
            j += 1
    return parts + [p[start:]]


def _expand(alt):
    """alt once for each combination of the choices of its plain groups."""
    m = _PLAIN_GROUP.search(alt)
    if not m:
        return [alt]
    return [each for choice in m.group(1).split("|")
            for each in _expand(alt[:m.start()] + choice + alt[m.end():])]


def _literal_runs(alt):
    """The pieces of literal text that every match of alt contains, in order."""
    runs, run, j = [], "", 0
    while j < len(alt):
        c, step = alt[j], 1
        if c == "\\" and alt[j + 1:j + 2] not in ("", RUNTIME) and not alt[j + 1].isalnum():
            c, step = alt[j + 1], 2  # an escaped character stands for itself
        elif c in _META:
            runs.append(run)
            run = ""
            if c == "[":
                j = _class_end(alt, j)
            elif c == "(":
                j = _group_end(alt, j)
            else:
                j += 2 if c == "\\" else 1
            continue
        quantifier = _QUANTIFIER.match(alt, j + step)
        if quantifier:  # a character that may be left out is not needed
            runs.append(run)
            run = ""
            j = quantifier.end()
            continue
        run += c
        j += step
    return [r for r in runs + [run] if r]


def _class_end(p, i):
    """The offset after the bracket expression that opens at p[i]."""
    j = i + 1
    if p[j:j + 1] == "^":
        j += 1
    if p[j:j + 1] == "]":
        j += 1
    while j < len(p) and p[j] != "]":
        if p[j] == "\\":
            j += 1
        elif p.startswith("[:", j) and ":]" in p[j + 2:]:
            j = p.index(":]", j + 2) + 1
        j += 1
    return j + 1


def _group_end(p, i):
    """The offset after the group that opens at p[i]."""
    depth, j = 0, i
    while j < len(p):
        if p[j] == "\\":
            j += 2
            continue
        if p[j] == "[":
            j = _class_end(p, j)
            continue
        depth += {"(": 1, ")": -1}.get(p[j], 0)
        j += 1
        if depth == 0:
            break
    return j
