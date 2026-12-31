"""Task-spec config: load, validate (clear errors), hot-reload on file change."""

from __future__ import annotations

import os
import re
import threading
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Literal

import yaml
from croniter import croniter
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

DURATION_RE = re.compile(r"^(\d+)([smhdw])$")
UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}

DEPLOY_CHECKS = {
    "cpu_per_request",
    "memory_per_request",
    "latency_p95",
    "error_rate",
    "throttling",
    "restarts_oom",
}
PERIODIC_CHECKS = {
    "info_flags_digest",
    "investigations_summary",
    "utilization_vs_requests",
    "growth_trend",
    "storage_fill_forecast",
    "restarts_oom",
    "deploy_verdicts_summary",
    "top_waste",
    "right_sizing",
    "cost_waste",
}
PUBLISHERS = {"stdout", "file", "slack", "jira", "github_pr"}


def parse_duration(value: str | int) -> int:
    """'15m' -> 900 seconds."""
    if isinstance(value, int):
        return value
    m = DURATION_RE.match(value.strip())
    if not m:
        raise ValueError(f"invalid duration {value!r}; use e.g. 30s, 15m, 1h, 7d")
    return int(m.group(1)) * UNIT_SECONDS[m.group(2)]


def fmt_duration(seconds: int) -> str:
    for unit in ("w", "d", "h", "m"):
        if seconds % UNIT_SECONDS[unit] == 0 and seconds >= UNIT_SECONDS[unit]:
            return f"{seconds // UNIT_SECONDS[unit]}{unit}"
    return f"{seconds}s"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MetricsCfg(Strict):
    url: str
    rate_window: str = "5m"  # raw series only; recorded series are fixed at 5m by the rules
    step: str = "1m"
    timeout_s: float = 30.0
    series: Literal["recorded", "raw"] = "recorded"  # deploy_impact:* recording rules


class TrafficProfile(Strict):
    per_pod: bool
    requests: str
    errors: str
    latency_p95: str


class TrafficCfg(Strict):
    default: str
    profiles: dict[str, TrafficProfile]
    assign: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _known_profiles(self) -> TrafficCfg:
        for name in [self.default, *self.assign.values()]:
            if name not in self.profiles:
                raise ValueError(f"traffic profile {name!r} is not defined in traffic.profiles")
        return self

    def profile_for(self, namespace: str, deployment: str) -> TrafficProfile:
        return self.profiles[self.assign.get(f"{namespace}/{deployment}", self.default)]


class Thresholds(Strict):
    cpu_per_request_pct: float = 10
    memory_per_pod_pct: float = 10
    latency_p95_pct: float = 15
    error_rate_pp: float = 0.5
    throttling_pp: float = 5
    early_warning_multiplier: float = 2


class DeployOverride(Strict):
    checkpoints: list[str] | None = None
    min_requests: int | None = None


class DeployReviewCfg(Strict):
    enabled: bool = True
    checkpoints: list[str]
    min_requests: int = 2000
    warmup: str = (
        "2m"  # excluded from the candidate window: young pods (cold caches, small heaps) skew results
    )
    compare: list[Literal["old_vs_new_image", "same_window_last_week"]]
    checks: list[str]
    final_checkpoint_extras: list[str] = Field(default_factory=list)
    publish: list[str]
    overrides: dict[str, DeployOverride] = Field(default_factory=dict)
    last_stable_min_runtime: str = "1h"  # a version that ran this long without a regression is "stable"
    batch_after_superseded: int = 2  # this many early-superseded versions in a row form a deploy train

    @field_validator("checkpoints")
    @classmethod
    def _cp(cls, v: list[str]) -> list[str]:
        secs = [parse_duration(x) for x in v]
        if secs != sorted(secs) or len(set(secs)) != len(secs):
            raise ValueError("checkpoints must be strictly increasing")
        return v

    @field_validator("checks")
    @classmethod
    def _checks(cls, v: list[str]) -> list[str]:
        unknown = set(v) - DEPLOY_CHECKS
        if unknown:
            raise ValueError(f"unknown deploy checks {sorted(unknown)}; known: {sorted(DEPLOY_CHECKS)}")
        return v

    @field_validator("publish")
    @classmethod
    def _pub(cls, v: list[str]) -> list[str]:
        unknown = set(v) - PUBLISHERS
        if unknown:
            raise ValueError(f"unknown publishers {sorted(unknown)}")
        return v

    def for_target(self, namespace: str, deployment: str) -> tuple[list[int], int]:
        o = self.overrides.get(f"{namespace}/{deployment}") or self.overrides.get(namespace)
        cps = (o.checkpoints if o and o.checkpoints else None) or self.checkpoints
        mr = o.min_requests if o and o.min_requests is not None else self.min_requests
        return [parse_duration(c) for c in cps], mr


NAMESPACE_PATTERN = re.compile(r"^[a-z0-9*?]([a-z0-9.*?-]*[a-z0-9*?])?$")  # DNS-1123 name with `*` / `?`


def _namespace_patterns(values: list[str]) -> list[str]:
    """Namespace names or `*`/`?` globs only: `[`, `]` and `!` would mean different things in fnmatch and
    PromQL, so they are refused rather than silently scoping one side differently."""
    bad = [v for v in values if not NAMESPACE_PATTERN.match(v)]
    if bad:
        raise ValueError(f"not a namespace name or */? glob: {bad}")
    return values


class Scope(Strict):
    namespaces: list[str] = Field(default_factory=lambda: ["*"])
    deployments: list[str] | None = None

    _check_namespaces = field_validator("namespaces")(_namespace_patterns)


class PeriodicReportCfg(Strict):
    name: str
    schedule: str
    scope: Scope = Field(default_factory=Scope)
    window: str
    checks: list[str]
    publish: list[str]
    focus: str | None = None

    @field_validator("schedule")
    @classmethod
    def _cron(cls, v: str) -> str:
        if not croniter.is_valid(v):
            raise ValueError(f"invalid cron expression {v!r}")
        return v

    @field_validator("window")
    @classmethod
    def _win(cls, v: str) -> str:
        parse_duration(v)
        return v

    @field_validator("checks")
    @classmethod
    def _checks(cls, v: list[str]) -> list[str]:
        unknown = set(v) - PERIODIC_CHECKS
        if unknown:
            raise ValueError(f"unknown periodic checks {sorted(unknown)}; known: {sorted(PERIODIC_CHECKS)}")
        return v


class RightSizingCfg(Strict):
    request_quantile: float = 0.95
    request_headroom: float = 1.2
    limit_headroom: float = 1.3
    window: str = "7d"  # rolling window; cut at the newest version whose review found a usage change
    low_confidence_below: str = "24h"
    high_confidence_from: str = "3d"


class CostCfg(Strict):
    usd_per_vcpu_hour: float = 0.04
    usd_per_gb_hour: float = 0.005
    placeholder: bool = True


class GitCfg(Strict):
    provider: Literal["github", "local", "none"] = "none"
    local_path: str = ""
    github_repo: str = ""
    github_api: str = "https://api.github.com"
    jira_key_regex: str = r"\b[A-Z][A-Z0-9]+-[0-9]+\b"


class PublisherCfg(BaseModel):
    model_config = ConfigDict(extra="allow")
    enabled: bool = True


class DefaultsCfg(Strict):
    """Cluster-wide defaults; per-app annotations override some of them."""

    exclude_namespaces: list[str] = Field(default_factory=list)
    slack_channel: str = ""

    _check_exclude = field_validator("exclude_namespaces")(_namespace_patterns)
    namespace_slack_channels: dict[str, str] = Field(default_factory=dict)


class AnomalyCfg(Strict):
    """Seasonal baseline: same time of day on each of the last `baseline_days` days, median + MAD."""

    baseline_days: int = 7
    consecutive_scans: int = 3
    min_baseline_samples: int = 3
    z_threshold: float = 4.0  # robust z-score, (value - median) / (1.4826 · MAD)


SCAN_CHECKS = {
    "cpu_per_request",
    "memory_per_request",
    "latency_p95",
    "error_rate",
    "throttling",
    "restarts_oom",
    "storage_fill_forecast",
}


class ScanCfg(Strict):
    enabled: bool = True
    interval: str = "5m"
    checks: list[str] = Field(default_factory=lambda: sorted(SCAN_CHECKS))
    anomaly: AnomalyCfg = Field(default_factory=AnomalyCfg)
    min_requests: int = 100  # per scan interval; below it cpu_per_request is not judged (ratio is noise)
    restarts_floor: float = 1.0  # restarts per interval above the seasonal median before it counts
    storage_forecast_days: float = 7.0  # flag PVCs predicted full sooner than this

    @field_validator("checks")
    @classmethod
    def _checks(cls, v: list[str]) -> list[str]:
        unknown = set(v) - SCAN_CHECKS
        if unknown:
            raise ValueError(f"unknown scan checks {sorted(unknown)}; known: {sorted(SCAN_CHECKS)}")
        return v


INVESTIGATION_TRIGGERS = {
    "deploy_regression",
    "batch_regression",
    "scan_anomaly",
    "oom_burst",
    "storage_forecast_lt_7d",
    "memory_forecast",
    "alert",
}


class InvestigationsCfg(Strict):
    enabled: bool = True
    triggers: list[str] = Field(default_factory=lambda: sorted(INVESTIGATION_TRIGGERS))
    cooldown_per_fingerprint: str = "2h"
    max_concurrent: int = 2
    max_per_hour: int = 6
    max_turns: int = 25
    max_budget_usd_per_run: float = 1.00
    daily_budget_usd: float = 20.00
    allow_adhoc_scripts: bool = True
    timeout: str = "10m"
    retry_backoff_s: int = 120  # a failed or waiting run is retried no sooner than this
    # tool server limits
    cluster_wide_metric_prefixes: list[str] = Field(
        default_factory=lambda: ["node_", "kube_node_", "machine_"]
    )
    promql_max_points: int = 11000
    promql_default_range: str = "1h"
    promql_min_step_s: int = 15
    tool_timeout_s: int = 30
    tool_max_output_bytes: int = 65536
    git_max_files: int = 50
    git_max_file_bytes: int = 32768
    agent_kubeconfig: str | None = (
        None  # kubeconfig of the read-only agent ServiceAccount; None = in-cluster SA
    )
    node_inspector_namespace: str = "deploy-impact"
    node_inspector_label: str = "app=deploy-impact-node-inspector"
    node_inspector_port: int = 9102
    node_inspector_urls: dict[str, str] = Field(
        default_factory=dict
    )  # node -> URL override (dev port-forwards)
    playbooks_root: str = "playbooks"  # stand-in for the deploy-impact-playbooks repo
    sandbox_wall_s: int = 60
    sandbox_cpu_s: int = 60
    sandbox_memory_mib: int = 1024
    # evidence validator
    number_tolerance: float = 0.01
    text_number_exempt_max_int: int = 10

    @field_validator("triggers")
    @classmethod
    def _triggers(cls, v: list[str]) -> list[str]:
        unknown = set(v) - INVESTIGATION_TRIGGERS
        if unknown:
            raise ValueError(f"unknown investigation triggers {sorted(unknown)}")
        return v


class HarnessCfg(Strict):
    runner: Literal["claude_cli", "agent_sdk"] = "claude_cli"
    model: str = "haiku"
    mcp_config: str = "config/agent-mcp.json"
    system_prompt: str = "config/prompts/investigator.md"


class ArtifactsCfg(Strict):
    root: str = "artifacts"
    profiles_root: str = "profiles"  # environment/app profiles, refreshed by discovery
    retention_days: dict[str, int] = Field(
        default_factory=lambda: {"scans": 30, "reviews": 90, "investigations": 90, "reports": 180}
    )


class EventsCfg(Strict):
    """Where Kubernetes events come from: auto = Kfuse if it holds them, else our collector."""

    source: Literal["auto", "collector", "kfuse"] = "auto"
    kfuse_url: str = ""
    kfuse_events_path: str = "/api/v1/events/query"
    kfuse_token_env: str = "KFUSE_TOKEN"


class DevCfg(Strict):
    time_scale: float = 1.0


class SlackCfg(Strict):
    """Inbound Slack (thread replies and reactions). Outbound posting is configured under `publishers`."""

    signing_secret_env: str = "SLACK_SIGNING_SECRET"  # unset → /slack/events answers 503 (fail closed)
    # Outbound: investigations are posted with chat.postMessage only when this is on and the token env is set
    post_investigations: bool = False
    bot_token_env: str = "SLACK_BOT_TOKEN"
    channel_env: str = "SLACK_CHANNEL"  # if set, every investigation goes to this channel (a test channel)
    api_url: str = "https://slack.com/api"
    timeout_s: float = Field(default=10, gt=0)
    max_event_age_s: int = Field(
        default=300, gt=0
    )  # Slack's replay window: older signed requests are refused
    max_body_bytes: int = Field(default=64_000, gt=0)  # checked before the signature is computed
    # Slack retries a delivery for about an hour; event ids are remembered comfortably longer, then pruned
    event_keep_s: int = Field(default=86_400, gt=0)
    max_follow_ups_per_thread: int = Field(default=3, ge=1)
    max_question_chars: int = Field(default=2000, ge=1)
    positive_reactions: list[str] = Field(
        default_factory=lambda: ["+1", "thumbsup", "white_check_mark", "heavy_check_mark"]
    )
    negative_reactions: list[str] = Field(default_factory=lambda: ["-1", "thumbsdown", "x"])
    feedback_history: int = Field(default=50, ge=1)  # votes kept per fingerprint, timeline entries per job

    @model_validator(mode="after")
    def _reactions_disjoint(self) -> SlackCfg:
        both = set(self.positive_reactions) & set(self.negative_reactions)
        if both:
            raise ValueError(f"reactions both positive and negative: {sorted(both)}")
        return self


class Config(Strict):
    cluster: str
    narrator: Literal["template", "claude_code", "api"] = "template"
    narrator_model: str = "haiku"
    defaults: DefaultsCfg = Field(default_factory=DefaultsCfg)
    metrics: MetricsCfg
    traffic: TrafficCfg
    thresholds: Thresholds = Field(default_factory=Thresholds)
    deploy_review: DeployReviewCfg
    reports: list[PeriodicReportCfg] = Field(default_factory=list)
    scan: ScanCfg = Field(default_factory=ScanCfg)
    investigations: InvestigationsCfg = Field(default_factory=InvestigationsCfg)
    harness: HarnessCfg = Field(default_factory=HarnessCfg)
    artifacts: ArtifactsCfg = Field(default_factory=ArtifactsCfg)
    right_sizing: RightSizingCfg = Field(default_factory=RightSizingCfg)
    cost: CostCfg = Field(default_factory=CostCfg)
    image_sha_regex: str = r"^v?[0-9]+\.[0-9]+\.[0-9]+-(?P<sha>[0-9a-f]{7,40})$"
    git: GitCfg = Field(default_factory=GitCfg)
    publishers: dict[str, PublisherCfg] = Field(default_factory=dict)
    events: EventsCfg = Field(default_factory=EventsCfg)
    slack: SlackCfg = Field(default_factory=SlackCfg)
    dev: DevCfg = Field(default_factory=DevCfg)

    @field_validator("image_sha_regex")
    @classmethod
    def _re(cls, v: str) -> str:
        rx = re.compile(v)
        if "sha" not in rx.groupindex:
            raise ValueError("image_sha_regex must contain a named group (?P<sha>...)")
        return v

    @model_validator(mode="after")
    def _unique_reports(self) -> Config:
        names = [r.name for r in self.reports]
        if len(names) != len(set(names)):
            raise ValueError("reports names must be unique")
        return self

    @property
    def exclude_namespaces(self) -> list[str]:
        return self.defaults.exclude_namespaces

    def namespace_excluded(self, namespace: str) -> bool:
        """`exclude_namespaces` entries are names or globs (`team-*`); the same rule everywhere, PromQL included."""
        return any(fnmatchcase(namespace, x) for x in self.exclude_namespaces)

    def report(self, name: str) -> PeriodicReportCfg:
        for r in self.reports:
            if r.name == name:
                return r
        raise KeyError(name)

    def scaled(self, seconds: int) -> float:
        """Real wall-clock delay for a nominal duration (dev time_scale)."""
        return seconds / max(self.dev.time_scale, 1e-9)


class ConfigError(Exception):
    pass


def _merge(base: Any, over: Any) -> Any:
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            out[k] = _merge(base.get(k), v) if k in base else v
        return out
    return over


def _read(p: Path, depth: int = 0) -> Any:
    try:
        raw: Any = yaml.safe_load(p.read_text())
    except FileNotFoundError as e:
        raise ConfigError(f"config file not found: {p}") from e
    except yaml.YAMLError as e:
        raise ConfigError(f"{p}: invalid YAML: {e}") from e
    if isinstance(raw, dict) and "base" in raw:
        if depth > 3:
            raise ConfigError(f"{p}: base: chain too deep")
        base = _read(p.parent / raw.pop("base"), depth + 1)
        raw = _merge(base, raw)
    return raw


def load_config(path: str | os.PathLike[str]) -> Config:
    """Load + validate. A file may start with `base: other.yaml` and override keys (deep merge)."""
    p = Path(path)
    raw = _read(p)
    try:
        return Config.model_validate(raw or {})
    except ValidationError as e:
        lines = [f"{p}: invalid config:"]
        for err in e.errors():
            loc = ".".join(str(x) for x in err["loc"])
            lines.append(f"  - {loc}: {err['msg']}")
        raise ConfigError("\n".join(lines)) from e


class ConfigHolder:
    """Holds the current config; reloads when the file's mtime changes. A bad edit keeps the old config."""

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._cfg = load_config(self.path)
        self._mtime = self.path.stat().st_mtime
        self.last_error: str | None = None

    def get(self) -> Config:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            return self._cfg
        if mtime != self._mtime:
            with self._lock:
                if mtime != self._mtime:
                    try:
                        self._cfg = load_config(self.path)
                        self.last_error = None
                    except ConfigError as e:
                        self.last_error = str(e)
                    self._mtime = mtime
        return self._cfg
