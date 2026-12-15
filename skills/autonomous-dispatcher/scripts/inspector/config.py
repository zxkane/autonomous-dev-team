"""Config loader: JSON file, `~` expanded in every path, validated on load."""
import dataclasses
import json
import os
import re
import zoneinfo
from typing import Any, Dict, List

from .model import Limits, Project

JOBS = ("daily", "weekly", "watchdog")
# A project id names the project's directory in the run directory, which the
# private-source purge deletes: one path component, never `.` or `..`.
_PROJECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class ConfigError(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class Slack:
    channel: str = ""
    token_ssm_parameter: str = ""
    token_ssm_region: str = ""


@dataclasses.dataclass(frozen=True)
class ModelCfg:
    launcher: List[str] = dataclasses.field(default_factory=list)
    model: str = ""
    cc_project: str = ""


@dataclasses.dataclass(frozen=True)
class SessionApp:
    app_id: str = ""
    pem_path: str = ""
    login: str = ""
    token_script: str = ""


@dataclasses.dataclass(frozen=True)
class PipelineRepo:
    repo: str = ""
    public: bool = True


@dataclasses.dataclass(frozen=True)
class Host:
    disk_paths: List[str] = dataclasses.field(default_factory=list)
    state_glob: str = ""


@dataclasses.dataclass(frozen=True)
class Watchdog:
    target_instance_id: str = ""
    target_region: str = ""
    last_success_path: str = ""
    target_label: str = ""
    stale_hours: int = 26
    realert_hours: int = 72


@dataclasses.dataclass(frozen=True)
class ReviewCfg:
    """The llm-team panel that reviews a draft before it reaches GitHub."""
    llm_team: str = ""
    team_config: str = ""
    team: str = "inspector"
    min_responders: int = 3
    timeout_seconds: int = 900


@dataclasses.dataclass(frozen=True)
class Config:
    timezone: str
    state_dir: str
    osv_binary: str
    slack: Slack
    model: ModelCfg
    session_app: SessionApp
    trusted_authors: List[str]
    deny_patterns: List[str]
    extra_write_dirs: List[str]
    limits: Limits
    pipeline_repo: PipelineRepo
    projects: List[Project]
    host: Host
    watchdog: Watchdog
    review: ReviewCfg = dataclasses.field(default_factory=ReviewCfg)

    def require(self, job: str) -> None:
        """Raise ConfigError unless everything `job` needs is present."""
        if job not in JOBS:
            raise ConfigError("unknown job %r (expected one of %s)" % (job, ", ".join(JOBS)))
        missing: List[str] = []

        def need(name: str, value: Any) -> None:
            if not value or (isinstance(value, str) and not value.strip()):
                missing.append(name)

        need("slack.channel", self.slack.channel)
        need("slack.token_ssm_parameter", self.slack.token_ssm_parameter)
        need("slack.token_ssm_region", self.slack.token_ssm_region)
        need("state_dir", self.state_dir)  # every job keeps its state there
        if job == "watchdog":
            w = self.watchdog
            need("watchdog.target_instance_id", w.target_instance_id)
            need("watchdog.target_region", w.target_region)
            need("watchdog.last_success_path", w.last_success_path)
            need("watchdog.target_label", w.target_label)
        else:
            need("projects", self.projects)
            need("model.launcher", self.model.launcher)
            need("model.model", self.model.model)
            need("session_app.app_id", self.session_app.app_id)
            need("session_app.pem_path", self.session_app.pem_path)
            need("session_app.login", self.session_app.login)
            need("session_app.token_script", self.session_app.token_script)
            need("trusted_authors", self.trusted_authors)
            need("pipeline_repo.repo", self.pipeline_repo.repo)
            need("review.llm_team", self.review.llm_team)
            need("review.team_config", self.review.team_config)
            if job == "daily":
                need("osv_binary", self.osv_binary)
        if missing:
            raise ConfigError("%s needs: %s" % (job, ", ".join(missing)))
        if job != "watchdog":
            # The review panel runs `bash <llm_team> --config <team_config>`
            # from a session's work directory: a relative path would not
            # find its file, and a missing one fails every review.
            for name, value in (("review.llm_team", self.review.llm_team),
                                ("review.team_config", self.review.team_config)):
                if not os.path.isabs(value):
                    raise ConfigError("%s must be an absolute path after ~ expansion" % name)
                if not os.path.isfile(value):
                    raise ConfigError("%s must name an existing regular file: %s" % (name, value))


def _path(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ConfigError("%s must be a string" % name)
    return os.path.expanduser(value) if value else value


def _obj(data: Dict[str, Any], key: str) -> Dict[str, Any]:
    v = data.get(key, {})
    if not isinstance(v, dict):
        raise ConfigError("%s must be an object" % key)
    return v


def _strs(v: Any, name: str, expand: bool = False) -> List[str]:
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ConfigError("%s must be a list of strings" % name)
    return [os.path.expanduser(x) for x in v] if expand else list(v)


def _fields(cls, raw: Dict[str, Any], name: str, path_fields=(), list_fields=(),
            path_list_fields=()):
    """Build dataclass `cls` from `raw`, rejecting unknown keys and wrong types."""
    known = {f.name: f for f in dataclasses.fields(cls)}
    unknown = sorted(set(raw) - set(known))
    if unknown:
        raise ConfigError("%s: unknown key(s): %s" % (name, ", ".join(unknown)))
    kwargs: Dict[str, Any] = {}
    for key, value in raw.items():
        label = "%s.%s" % (name, key)
        if key in path_fields:
            kwargs[key] = _path(value, label)
        elif key in list_fields:
            kwargs[key] = _strs(value, label)
        elif key in path_list_fields:
            kwargs[key] = _strs(value, label, expand=True)
        else:
            expected = known[key].type
            if expected is bool:
                ok = isinstance(value, bool)
            elif expected is int:
                ok = isinstance(value, int) and not isinstance(value, bool)
            elif expected is str:
                ok = isinstance(value, str)
            else:
                ok = True
            if not ok:
                raise ConfigError("%s must be %s" % (label, expected.__name__))
            kwargs[key] = value
    return cls(**kwargs)


def _project(raw: Any, index: int) -> Project:
    name = "projects[%d]" % index
    if not isinstance(raw, dict):
        raise ConfigError("%s must be an object" % name)
    for req in ("id", "repo", "local_dir", "tick_log", "cron_marker"):
        if not raw.get(req):
            raise ConfigError("%s.%s is required" % (name, req))
    if "public" not in raw:
        raise ConfigError("%s.public is required" % name)
    raw = dict(raw)
    if raw.get("metrics_path") is None:
        raw.pop("metrics_path", None)
    project = _fields(Project, raw, name, path_fields=("local_dir", "tick_log", "metrics_path"),
                      list_fields=("exclude_head_prefixes",))
    if not _PROJECT_ID.fullmatch(project.id):
        raise ConfigError("%s.id must be one path component: a letter or digit, then up to "
                          "63 letters, digits, '.', '_' or '-'" % name)
    return project


def load_config(path: str) -> Config:
    path = os.path.expanduser(path)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except OSError as exc:
        raise ConfigError("cannot read %s: %s" % (path, exc))
    except ValueError as exc:
        raise ConfigError("invalid JSON in %s: %s" % (path, exc))
    if not isinstance(data, dict):
        raise ConfigError("top level of %s must be an object" % path)

    unknown = sorted(set(data) - {f.name for f in dataclasses.fields(Config)})
    if unknown:
        raise ConfigError("unknown top-level key(s): %s" % ", ".join(unknown))

    def text(key: str, default: str = "") -> str:
        v = data.get(key, default)
        if not isinstance(v, str):
            raise ConfigError("%s must be a string" % key)
        return v

    projects_raw = data.get("projects", [])
    if not isinstance(projects_raw, list):
        raise ConfigError("projects must be a list")
    projects = [_project(p, i) for i, p in enumerate(projects_raw)]
    ids = [p.id for p in projects]
    if len(ids) != len(set(ids)):
        raise ConfigError("projects: duplicate id")
    repos = [p.repo for p in projects]
    if len(repos) != len(set(repos)):
        raise ConfigError("projects: duplicate repo")
    watchdog = _fields(Watchdog, _obj(data, "watchdog"), "watchdog")
    # A path on the remote host: never expanded with the local home.
    if watchdog.last_success_path and not watchdog.last_success_path.startswith("/"):
        raise ConfigError("watchdog.last_success_path must be an absolute path")
    review = _fields(ReviewCfg, _obj(data, "review"), "review", path_fields=("llm_team", "team_config"))
    for key in ("min_responders", "timeout_seconds"):
        if getattr(review, key) < 1:
            raise ConfigError("review.%s must be at least 1" % key)
    state_dir = _path(data.get("state_dir", "~/.local/state/pa-inspector"), "state_dir")
    # A relative one would put the state in whatever directory a job starts in.
    # An empty one is left to require(), which names it as missing.
    if state_dir and not os.path.isabs(state_dir):
        raise ConfigError("state_dir must be an absolute path after ~ expansion")
    timezone = text("timezone", "UTC")
    try:
        zoneinfo.ZoneInfo(timezone)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        raise ConfigError("timezone %r is not a known time zone name" % timezone)
    return Config(
        timezone=timezone,
        state_dir=state_dir,
        osv_binary=_path(data.get("osv_binary", ""), "osv_binary"),
        slack=_fields(Slack, _obj(data, "slack"), "slack"),
        model=_fields(ModelCfg, _obj(data, "model"), "model", list_fields=("launcher",)),
        session_app=_fields(SessionApp, _obj(data, "session_app"), "session_app",
                            path_fields=("pem_path", "token_script")),
        trusted_authors=_strs(data.get("trusted_authors", []), "trusted_authors"),
        deny_patterns=_strs(data.get("deny_patterns", []), "deny_patterns"),
        extra_write_dirs=_strs(data.get("extra_write_dirs", []), "extra_write_dirs", expand=True),
        limits=_fields(Limits, _obj(data, "limits"), "limits"),
        pipeline_repo=_fields(PipelineRepo, _obj(data, "pipeline_repo"), "pipeline_repo"),
        projects=projects,
        host=_fields(Host, _obj(data, "host"), "host", path_list_fields=("disk_paths",),
                    path_fields=("state_glob",)),
        watchdog=watchdog,
        review=review,
    )
