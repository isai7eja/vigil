"""All PromQL lives here so promql-reviewer has one place to check (rules: CLAUDE.md "Metric rules").

Approach: first resolve the exact pods of one version of a deployment (owner join + image label), then
select metrics with `pod=~"^(p1|p2)$"`. Exact names from the join — never name prefixes. Range selectors over
the whole window [L] evaluated at the window end give window averages and include pods that died mid-window.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

CADVISOR = 'container!="", container!="POD"'
RECORDED_RATE_WINDOW = "5m"  # the deploy_impact:* rules use rate(...[5m])


def q(s: str) -> str:
    """Escape a value for use inside a PromQL double-quoted string."""
    return s.replace("\\", "\\\\").replace('"', '\\"')


def image_regex(image: str) -> str:
    """kube-state-metrics/cAdvisor report 'docker.io/demo/x:tag' for 'demo/x:tag'; match both forms."""
    bare = re.sub(r"^(docker\.io/)?(library/)?", "", image)
    return f"(docker\\\\.io/)?(library/)?{rx(bare)}"


def rx(value: str) -> str:
    """Regex-escape a literal and escape it again for a PromQL double-quoted string."""
    return re.escape(value).replace("\\", "\\\\")


def glob_rx(pattern: str) -> str:
    """A namespace name or glob (`*`, `?`) as a PromQL regex body, matching like fnmatch does."""
    return rx(pattern).replace("\\\\*", ".*").replace("\\\\?", ".")


def pods_regex(pods: list[str]) -> str:
    return "^(" + "|".join(rx(p) for p in sorted(pods)) + ")$"


def pod_deployment(ns_sel: str, deployment: str | None = None) -> str:
    """Series (namespace, pod, deployment) = 1 for every pod owned by a Deployment via its ReplicaSet."""
    rs_sel = f'{ns_sel}, owner_kind="Deployment"'
    if deployment:
        rs_sel += f', owner_name="{q(deployment)}"'
    return (
        "max by (namespace, pod, deployment) ("
        f' max by (namespace, pod, replicaset) (label_replace(kube_pod_owner{{{ns_sel}, owner_kind="ReplicaSet"}},'
        ' "replicaset", "$1", "owner_name", "(.*)"))'
        " * on (namespace, replicaset) group_left (deployment)"
        f" max by (namespace, replicaset, deployment) (label_replace(kube_replicaset_owner{{{rs_sel}}},"
        ' "deployment", "$1", "owner_name", "(.*)"))'
        ")"
    )


def version_pods(namespace: str, deployment: str, image: str | None, window_s: int, step: str) -> str:
    """Pods of `deployment` (optionally only those running `image`) that existed at any time in the window."""
    ns_sel = f'namespace="{q(namespace)}"'
    base = pod_deployment(ns_sel, deployment)
    if image:
        base = (
            f"{base} * on (namespace, pod) group_left ()"
            f' max by (namespace, pod) (kube_pod_container_info{{{ns_sel}, image=~"{image_regex(image)}"}})'
        )
    return f"max by (pod) (max_over_time(({base})[{window_s}s:{step}]))"


@dataclass(frozen=True)
class Series:
    """Source of per-container usage. `recorded` (default): the deploy_impact:* recording rules,
    which already apply the metric rules and keep `pod`/`container` labels, so exact-pod selection still
    works. `raw`: cAdvisor directly (replaying fixtures recorded before the rules existed).
    """

    recorded: bool
    rate_w: str = RECORDED_RATE_WINDOW

    def cpu(self, sel: str) -> str:
        """CPU cores per container (rate of the usage counter)."""
        if self.recorded:
            return f"deploy_impact:container_cpu:rate5m{{{sel}}}"
        return f"rate(container_cpu_usage_seconds_total{{{sel}, {CADVISOR}}}[{self.rate_w}])"

    def mem_selector(self, sel: str) -> str:
        """Plain series selector, for range functions (`avg_over_time(...[w])`); callers `max by` container."""
        if self.recorded:
            return f"deploy_impact:container_memory_working_set:bytes{{{sel}}}"
        return f"container_memory_working_set_bytes{{{sel}, {CADVISOR}}}"

    def mem(self, sel: str) -> str:
        """Working-set bytes per container, one series each (cAdvisor can briefly hold two after a restart)."""
        return f"max by (namespace, pod, container) ({self.mem_selector(sel)})"

    def throttled(self, sel: str) -> str:
        if self.recorded:
            return f"deploy_impact:container_cpu_cfs_throttled_periods:rate5m{{{sel}}}"
        return f"rate(container_cpu_cfs_throttled_periods_total{{{sel}, {CADVISOR}}}[{self.rate_w}])"

    def periods(self, sel: str) -> str:
        if self.recorded:
            return f"deploy_impact:container_cpu_cfs_periods:rate5m{{{sel}}}"
        return f"rate(container_cpu_cfs_periods_total{{{sel}, {CADVISOR}}}[{self.rate_w}])"


def series_for(recorded: bool, rate_w: str) -> Series:
    return Series(recorded, RECORDED_RATE_WINDOW if recorded else rate_w)


def _pods(ns: str, pods: str) -> str:
    return f'namespace="{q(ns)}", pod=~"{pods}"'


def cpu_cores(ns: str, pods: str, window_s: int, step: str, s: Series) -> str:
    """Average total CPU cores used by the pod set while it existed in the window."""
    return f"avg_over_time((sum({s.cpu(_pods(ns, pods))}))[{window_s}s:{step}])"


def window_avg(expr: str, window_s: int, step: str) -> str:
    """Average of an instant expression over the window (steps without data are skipped)."""
    return f"avg_over_time(({expr})[{window_s}s:{step}])"


def window_count(expr: str, window_s: int, step: str) -> str:
    """Number of steps in the window where the expression had data (coverage)."""
    return f"count_over_time(({expr})[{window_s}s:{step}])"


def memory_per_pod_avg(ns: str, pods: str, window_s: int, s: Series) -> str:
    """Average working-set bytes per pod (all app containers summed) over the window."""
    return f"avg(sum by (pod) (max by (pod, container) (avg_over_time({s.mem_selector(_pods(ns, pods))}[{window_s}s]))))"


def memory_per_pod_quantile(ns: str, pods: str, window_s: int, step: str, quantile: float, s: Series) -> str:
    return (
        f"quantile_over_time({quantile}, (max(sum by (pod) ({s.mem(_pods(ns, pods))})))[{window_s}s:{step}])"
    )


def memory_per_pod_peak(ns: str, pods: str, window_s: int, step: str, s: Series) -> str:
    return f"max_over_time((max(sum by (pod) ({s.mem(_pods(ns, pods))})))[{window_s}s:{step}])"


def cpu_per_pod_quantile(ns: str, pods: str, window_s: int, step: str, s: Series, quantile: float) -> str:
    return (
        f"quantile_over_time({quantile}, (max(sum by (pod) ({s.cpu(_pods(ns, pods))})))[{window_s}s:{step}])"
    )


def cpu_per_pod_peak(ns: str, pods: str, window_s: int, step: str, s: Series) -> str:
    return f"max_over_time((max(sum by (pod) ({s.cpu(_pods(ns, pods))})))[{window_s}s:{step}])"


def throttling_ratio(ns: str, pods: str, window_s: int, step: str, s: Series) -> str:
    sel = _pods(ns, pods)
    # steps where the pods ran no CFS periods are dropped (0/0 would make the whole window NaN)
    return window_avg(f"sum({s.throttled(sel)}) / (sum({s.periods(sel)}) > 0)", window_s, step)


def restarts(ns: str, pods: str, window_s: int) -> str:
    return (
        f'sum(increase(kube_pod_container_status_restarts_total{{namespace="{q(ns)}", pod=~"{pods}"}}'
        f"[{window_s}s]))"
    )


def oom_terminations(ns: str, pods: str, window_s: int, step: str) -> str:
    """Containers whose last termination was OOMKilled at any time in the window (events are primary)."""
    return (
        "count(max_over_time(kube_pod_container_status_last_terminated_reason{"
        f'namespace="{q(ns)}", pod=~"{pods}", reason="OOMKilled"}}[{window_s}s]) > 0)'
    )


def resource_per_pod(kind: str, ns: str, pods: str, resource: str) -> str:
    """Current requests/limits per pod (max over pods), from kube-state-metrics."""
    metric = f"kube_pod_container_resource_{kind}"
    return f'max(sum by (pod) ({metric}{{namespace="{q(ns)}", pod=~"{pods}", resource="{resource}"}}))'


def replicas(ns: str, deployment: str) -> str:
    return f'max(kube_deployment_spec_replicas{{namespace="{q(ns)}", deployment="{q(deployment)}"}})'


def traffic(template: str, ns: str, deployment: str, service: str, pods: str, rate_w: str) -> str:
    return (
        template.replace("{ns}", q(ns))
        .replace("{deployment}", q(deployment))
        .replace("{service}", q(service))
        .replace("{pods}", pods)
        .replace("{rw}", rate_w)
    )


# ---------- periodic (namespace/cluster scope) ----------


def ns_selector(namespaces: list[str], exclude: list[str]) -> str:
    """Namespace matchers for a scope: names or `*`/`?` globs to include (`["*"]` = all), then excludes.

    Every series these selectors are used on (container, kube-state-metrics, `deploy_impact:*`) carries a
    namespace label. An include list that is or contains an all-`*` pattern means "all", so it can never turn
    into a regex that also matches an empty namespace; with nothing else to say, `namespace!=""` is the scope.
    """
    parts = []
    if namespaces and not any(set(n) == {"*"} for n in namespaces):
        parts.append(f'namespace=~"^({"|".join(glob_rx(n) for n in namespaces)})$"')
    if exclude:
        parts.append(f'namespace!~"^({"|".join(glob_rx(n) for n in exclude)})$"')
    return ", ".join(parts) or 'namespace!=""'


def by_deployment(inner_per_pod: str, ns_sel: str) -> str:
    """Attach `deployment` to a per-(namespace,pod) expression and sum by (namespace, deployment)."""
    return (
        f"sum by (namespace, deployment) (({inner_per_pod})"
        f" * on (namespace, pod) group_left (deployment) {pod_deployment(ns_sel)})"
    )


def dep_cpu_usage_avg(ns_sel: str, window_s: int, step: str, s: Series) -> str:
    per_pod = f"sum by (namespace, pod) ({s.cpu(ns_sel)})"
    return f"avg_over_time(({by_deployment(per_pod, ns_sel)})[{window_s}s:{step}])"


def dep_cpu_usage_quantile(ns_sel: str, window_s: int, step: str, s: Series, quantile: float) -> str:
    per_pod = f"sum by (namespace, pod) ({s.cpu(ns_sel)})"
    return f"quantile_over_time({quantile}, ({by_deployment(per_pod, ns_sel)})[{window_s}s:{step}])"


def dep_mem_usage_avg(ns_sel: str, window_s: int, step: str, s: Series) -> str:
    per_pod = f"sum by (namespace, pod) ({s.mem(ns_sel)})"
    return f"avg_over_time(({by_deployment(per_pod, ns_sel)})[{window_s}s:{step}])"


def dep_mem_usage_quantile(ns_sel: str, window_s: int, step: str, quantile: float, s: Series) -> str:
    per_pod = f"sum by (namespace, pod) ({s.mem(ns_sel)})"
    return f"quantile_over_time({quantile}, ({by_deployment(per_pod, ns_sel)})[{window_s}s:{step}])"


def dep_requests(ns_sel: str, resource: str, window_s: int, step: str) -> str:
    per_pod = (
        f'sum by (namespace, pod) (kube_pod_container_resource_requests{{{ns_sel}, resource="{resource}"}})'
    )
    return f"avg_over_time(({by_deployment(per_pod, ns_sel)})[{window_s}s:{step}])"


def dep_restarts(ns_sel: str, window_s: int) -> str:
    per_pod = f"sum by (namespace, pod) (increase(kube_pod_container_status_restarts_total{{{ns_sel}}}[{window_s}s]))"
    return by_deployment(per_pod, ns_sel)


def dep_replicas(ns_sel: str) -> str:
    return f"max by (namespace, deployment) (kube_deployment_spec_replicas{{{ns_sel}}})"


def pvc_used(ns_sel: str) -> str:
    return f"max by (namespace, persistentvolumeclaim) (kubelet_volume_stats_used_bytes{{{ns_sel}}})"


def pvc_capacity(ns_sel: str) -> str:
    return f"max by (namespace, persistentvolumeclaim) (kubelet_volume_stats_capacity_bytes{{{ns_sel}}})"


def pvc_growth_per_s(ns_sel: str, window_s: int) -> str:
    """Least-squares slope (bytes/s) of PVC usage over the window."""
    return f"max by (namespace, persistentvolumeclaim) (deriv(kubelet_volume_stats_used_bytes{{{ns_sel}}}[{window_s}s]))"


# ---------- continuous scan (recorded deploy_impact:* series; one query per metric for all apps) ----------
# Each returns one series per (namespace, deployment): the average over the last scan interval.


def _rec_avg(series: str, ns_sel: str, interval_s: int, agg: str = "sum") -> str:
    return f"{agg} by (namespace, deployment) (avg_over_time({series}{{{ns_sel}}}[{interval_s}s]))"


def rec_cpu_per_request(ns_sel: str, interval_s: int, min_requests: int) -> str:
    """CPU core-seconds per request, only for apps with ≥ `min_requests` requests in the interval
    (below that the ratio is noise; those apps get no value, so no judgement)."""
    traffic = (
        f"sum by (namespace, deployment) (avg_over_time(deploy_impact:deployment_requests:rate5m{{{ns_sel}}}"
        f"[{interval_s}s])) * {interval_s} >= {min_requests}"
    )
    ratio = _rec_avg("deploy_impact:deployment_cpu_per_request:ratio", ns_sel, interval_s)
    return f"{ratio} and on (namespace, deployment) ({traffic})"


def rec_memory_per_pod(ns_sel: str, interval_s: int) -> str:
    """Working-set bytes per pod (memory does not scale with traffic; same choice as the deploy review)."""
    return (
        f"{_rec_avg('deploy_impact:deployment_memory:sum', ns_sel, interval_s)}"
        f" / {_rec_avg('deploy_impact:deployment_pods:count', ns_sel, interval_s)}"
    )


def rec_latency_p95(ns_sel: str, interval_s: int) -> str:
    return _rec_avg("deploy_impact:deployment_latency_p95:5m", ns_sel, interval_s, agg="max")


def rec_error_ratio(ns_sel: str, interval_s: int) -> str:
    return _rec_avg("deploy_impact:deployment_error_ratio:5m", ns_sel, interval_s, agg="max")


def rec_throttling(ns_sel: str, interval_s: int) -> str:
    """Worst container's throttled-period ratio in the Deployment."""
    return _rec_avg("deploy_impact:container_throttling:ratio5m", ns_sel, interval_s, agg="max")


def rec_restarts(ns_sel: str, interval_s: int) -> str:
    """Container restarts during the scan interval (counter → increase), attached to Deployments via owners."""
    return (
        f"sum by (namespace, deployment) (increase(kube_pod_container_status_restarts_total{{{ns_sel}}}[{interval_s}s])"
        f" * on (namespace, pod) group_left (deployment) deploy_impact:pod_deployment:info{{{ns_sel}}})"
    )


PVC_FORECAST_FIT_S = 6 * 3600


def rec_pvc_days_until_full(ns_sel: str) -> str:
    """Days until each growing PVC is full, from a least-squares fit of usage over the last 6h."""
    key = "namespace, persistentvolumeclaim"
    return (
        f"(max by ({key}) (kubelet_volume_stats_capacity_bytes{{{ns_sel}}})"
        f" - max by ({key}) (kubelet_volume_stats_used_bytes{{{ns_sel}}}))"
        f" / (max by ({key}) (deriv(kubelet_volume_stats_used_bytes{{{ns_sel}}}[{PVC_FORECAST_FIT_S}s])) > 0)"
        " / 86400"
    )


# ---------- recording-rule equivalence ----------
# Each pair: (raw expression applying the metric rules directly, recorded deploy_impact:* expression),
# one series per (namespace, deployment). `deploy-impact verify-rules` evaluates both at the instant of the
# last rule evaluation (RULE_EVAL_TIME), where they must agree within 1%.

RULE_EVAL_TIME = "max(timestamp(deploy_impact:deployment_memory:sum))"


def rule_equivalence(ns_sel: str, rate_w: str = "5m") -> dict[str, tuple[str, str]]:
    def rec(series: str, extra: str = "") -> str:
        return f"sum by (namespace, deployment) ({series}{{{ns_sel}{extra}}})"

    cpu = (
        f"sum by (namespace, pod) (rate(container_cpu_usage_seconds_total{{{ns_sel}, {CADVISOR}}}[{rate_w}]))"
    )
    mem = f"sum by (namespace, pod) (max by (namespace, pod, container) (container_memory_working_set_bytes{{{ns_sel}, {CADVISOR}}}))"

    def req(r: str) -> str:
        return f'sum by (namespace, pod) (kube_pod_container_resource_requests{{{ns_sel}, resource="{r}"}})'

    return {
        "cpu_cores": (by_deployment(cpu, ns_sel), rec("deploy_impact:deployment_cpu:sum")),
        "memory_bytes": (by_deployment(mem, ns_sel), rec("deploy_impact:deployment_memory:sum")),
        "cpu_requests": (
            by_deployment(req("cpu"), ns_sel),
            rec("deploy_impact:deployment_resource_requests:sum", ', resource="cpu"'),
        ),
        "memory_requests": (
            by_deployment(req("memory"), ns_sel),
            rec("deploy_impact:deployment_resource_requests:sum", ', resource="memory"'),
        ),
    }


# ---------- discovery ----------
# Instant queries only, so discovery runs against any Prometheus-compatible endpoint and replays from fixtures.

SECTION4_METRICS = (
    "container_cpu_usage_seconds_total",
    "container_memory_working_set_bytes",
    "container_cpu_cfs_throttled_periods_total",
    "container_cpu_cfs_periods_total",
    "kube_pod_container_resource_requests",
    "kube_pod_container_resource_limits",
    "kube_pod_owner",
    "kube_replicaset_owner",
    "kube_pod_container_info",
    "kubelet_volume_stats_used_bytes",
    "kubelet_volume_stats_capacity_bytes",
    "nginx_ingress_controller_requests",
)
INFRA_JOBS = "kubelet|kube-state-metrics|node-exporter|apiserver|coredns"
SCRAPE_PROBE_S = 600


def disc_metric_present(name: str) -> str:
    return f"count({name})"


def disc_scrape_interval_by_job() -> str:
    """Seconds between scrapes per job, from how many `up` samples the last 10 min hold."""
    return f"{SCRAPE_PROBE_S} / max by (job) (count_over_time(up[{SCRAPE_PROBE_S}s]))"


def disc_recorded_series() -> str:
    return 'count by (__name__) ({__name__=~"deploy_impact:.+"})'


def disc_deployments(ns_sel: str) -> str:
    return f"count by (namespace, deployment) (deploy_impact:pod_deployment:info{{{ns_sel}}})"


def disc_containers(ns: str, deployment: str) -> str:
    """Containers and images of one Deployment's current pods."""
    return (
        f'count by (container, image) (deploy_impact:pod_container_image:info{{namespace="{q(ns)}"}}'
        f' and on (namespace, pod) deploy_impact:pod_deployment:info{{namespace="{q(ns)}", deployment="{q(deployment)}"}})'
    )


def disc_app_metrics(ns: str, deployment: str) -> str:
    """Metric names the app's own pods expose (infrastructure exporters excluded)."""
    return (
        f'count by (__name__) ({{namespace="{q(ns)}", job!~"{INFRA_JOBS}", __name__!~"deploy_impact:.+"}}'
        f' and on (namespace, pod) deploy_impact:pod_deployment:info{{namespace="{q(ns)}", deployment="{q(deployment)}"}})'
    )


def disc_ingress_hosts(ns: str, service: str) -> str:
    return f'count by (host, path) (kube_ingress_path{{namespace="{q(ns)}", service_name="{q(service)}"}})'


def disc_baseline(series: str, ns: str, deployment: str, window_s: int) -> str:
    """Median over the window of a per-Deployment recorded series (typical value for the app profile)."""
    return (
        f"quantile_over_time(0.5, (sum by (namespace, deployment) "
        f'({series}{{namespace="{q(ns)}", deployment="{q(deployment)}"}}))[{window_s}s:5m])'
    )
