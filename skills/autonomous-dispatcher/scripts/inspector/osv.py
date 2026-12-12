"""OSV-Scanner source: unpack a repo tarball, scan it, turn the JSON into findings."""
import dataclasses
import json
import math
import os
import pathlib
import tarfile
from typing import Dict, FrozenSet, List, Optional, Tuple

from .model import Finding, Project
from .runner import Runner

SCAN_TIMEOUT = 600  # seconds
# tarfile's "data" filter came with Python 3.12 and was backported to these.
_FILTER_PYTHONS = "Python 3.10.12+, 3.11.4+ or 3.12+"
_NO_PACKAGES_RC = 128
# Longest fixed version and advisory ID (a group's IDs and their aliases) kept,
# as weekly._cves cuts them: they are the advisory's own text, and they reach
# the session's input.json.
FIELD_MAX = 100
_DB_SEVERITY = {"CRITICAL": "critical", "HIGH": "high", "MODERATE": "medium",
                "MEDIUM": "medium", "LOW": "low"}
_RANK = {"unknown": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}


class OsvError(Exception):
    """Scan or unpack failure. Messages never carry scanner output."""


@dataclasses.dataclass(frozen=True)
class Advisory:
    """One advisory group of one package. It keeps no free text from the
    advisory (its summary or details): anyone who maintains a dependency can
    publish an advisory, so that text is strangers' text."""
    ids: FrozenSet[str]
    package: str
    version: str
    ecosystem: str
    severity: str
    score: Optional[float]
    fixed: List[str]
    source_path: str


def _has_data_filter() -> bool:
    return hasattr(tarfile, "data_filter")


def extract_tarball(path: str, dest: str) -> str:
    """Unpack with the "data" filter; return the one top-level directory.

    Fails closed: a missing filter (refused before the archive is opened), a
    rejected member or any layout other than exactly one top-level directory
    raises OsvError.
    """
    if not _has_data_filter():
        raise OsvError("unpacking needs the tarfile data filter: %s" % _FILTER_PYTHONS)
    try:
        with tarfile.open(path) as tf:
            tops = set()
            for name in tf.getnames():
                parts = pathlib.PurePosixPath(name.lstrip("/")).parts
                if parts:
                    tops.add(parts[0])
            if len(tops) != 1:
                raise OsvError("tarball has %d top-level entries, expected 1"
                               % len(tops))
            tf.extractall(dest, filter="data")
    except (tarfile.TarError, OSError, TypeError, ValueError) as exc:
        raise OsvError("cannot unpack tarball: %s" % type(exc).__name__) from exc
    top = os.path.join(os.path.abspath(dest), tops.pop())
    if os.path.islink(top) or not os.path.isdir(top):
        raise OsvError("tarball top-level entry is not a directory")
    return top


def scan(runner: Runner, binary: str, src_dir: str) -> dict:
    argv = [binary, "scan", "source", "-r", "--format", "json", src_dir]
    res = runner.run(argv, timeout=SCAN_TIMEOUT)
    if res.returncode == _NO_PACKAGES_RC:
        return {"results": []}
    if res.returncode not in (0, 1):
        raise OsvError("osv-scanner failed with rc %d" % res.returncode)
    try:
        report = json.loads(res.stdout)
    except ValueError as exc:
        raise OsvError("osv-scanner output is not JSON (rc %d)"
                       % res.returncode) from exc
    if not isinstance(report, dict) or not isinstance(report.get("results", []), list):
        raise OsvError("osv-scanner output has an unexpected shape")
    prefix = src_dir.rstrip("/") + "/"
    for result in report.get("results", []):
        source = result.get("source") if isinstance(result, dict) else None
        if isinstance(source, dict) and str(source.get("path", "")).startswith(prefix):
            source["path"] = source["path"][len(prefix):]
    return report


def _score(max_severity) -> Optional[float]:
    try:
        value = float(max_severity)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def severity_class(max_severity, vulns: List[dict]) -> str:
    score = _score(max_severity)
    if score is not None:
        if score >= 9.0:
            return "critical"
        if score >= 7.0:
            return "high"
        if score >= 4.0:
            return "medium"
        return "low"
    best = "unknown"
    for vuln in vulns:
        db = vuln.get("database_specific")
        label = _DB_SEVERITY.get(str(db.get("severity", "")).upper()) \
            if isinstance(db, dict) else None
        if label and _RANK[label] > _RANK[best]:
            best = label
    return best


def _cut(value):
    """An advisory string cut to FIELD_MAX characters; any other value as it is."""
    return value[:FIELD_MAX] if isinstance(value, str) else value


def _fixed_versions(vulns: List[dict], package: str) -> List[str]:
    fixed: List[str] = []
    for vuln in vulns:
        for affected in vuln.get("affected") or []:
            if (affected.get("package") or {}).get("name") != package:
                continue
            for rng in affected.get("ranges") or []:
                for event in rng.get("events") or []:
                    version = _cut(event.get("fixed"))
                    if version and version not in fixed:
                        fixed.append(version)
    return fixed


def advisories(report: dict) -> List[Advisory]:
    out: List[Advisory] = []
    for result in report.get("results") or []:
        path = (result.get("source") or {}).get("path", "")
        for pkg in result.get("packages") or []:
            info = pkg.get("package") or {}
            name = info.get("name", "")
            vulns = pkg.get("vulnerabilities") or []
            for group in pkg.get("groups") or []:
                group_ids = set(group.get("ids") or [])
                members = [v for v in vulns if v.get("id") in group_ids]
                ids = group_ids | set(group.get("aliases") or [])
                for vuln in members:
                    ids |= set(vuln.get("aliases") or [])
                ids = {_cut(i) for i in ids}  # cut after `members` matched the full IDs
                if not ids:
                    continue
                max_severity = group.get("max_severity")
                out.append(Advisory(
                    ids=frozenset(ids), package=name,
                    version=info.get("version", ""),
                    ecosystem=info.get("ecosystem", ""),
                    severity=severity_class(max_severity, members),
                    score=_score(max_severity),
                    fixed=_fixed_versions(members, name), source_path=path))
    return out


def _detail_line(adv: Advisory) -> str:
    """Package, version, lockfile path and fixed versions; the finding carries
    the IDs and the severity."""
    fixed = ", ".join(adv.fixed) if adv.fixed else "no fixed version known"
    return "%s %s (%s). Fixed in: %s" % (adv.package, adv.version, adv.source_path, fixed)


def cve_findings(project: Project,
                 advs: List[Advisory]) -> Tuple[List[Finding], List[Advisory]]:
    """critical/high advisories become findings (merged per key); the rest are
    returned for the weekly report."""
    merged: Dict[str, List[Advisory]] = {}
    rest: List[Advisory] = []
    for adv in advs:
        if adv.severity in ("critical", "high"):
            key = "cve:%s:%s" % (project.repo, min(adv.ids))
            merged.setdefault(key, []).append(adv)
        else:
            rest.append(adv)
    findings = []
    for key, group in merged.items():
        ids = frozenset().union(*(a.ids for a in group))
        first_id = min(group[0].ids)
        lines = list(dict.fromkeys(_detail_line(a) for a in group))
        findings.append(Finding(
            key=key, kind="cve", project=project.id, repo=project.repo,
            title="%s %s: %s" % (group[0].package, group[0].version, first_id),
            detail="\n".join(lines),
            url="https://osv.dev/vulnerability/%s" % first_id,
            severity=max((a.severity for a in group), key=_RANK.__getitem__),
            ids=ids, needs_proposal=True))
    return findings, rest
