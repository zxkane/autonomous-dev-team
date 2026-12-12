"""What the pipeline writes as its own records, read from its sources under
skills/ for the reserved-marker drift tests (P7)."""
import os
import re

from inspector import guard

SKILLS = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(guard.__file__)),
                                       os.pardir, os.pardir, os.pardir))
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
