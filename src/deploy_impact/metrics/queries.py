"""All PromQL lives here so promql-reviewer has one place to check (rules: CLAUDE.md "Metric rules").

Approach: first resolve the exact pods of one version of a deployment (owner join + image label), then
select metrics with `pod=~"^(p1|p2)$"`. Exact names from the join — never name prefixes. Range selectors over
the whole window [L] evaluated at the window end give window averages and include pods that died mid-window.
"""

from __future__ import annotations

import re

CADVISOR = 'container!="", container!="POD"'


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


def cpu_cores(ns: str, pods: str, window_s: int, step: str, rate_w: str) -> str:
    """Average total CPU cores used by the pod set while it existed in the window."""
    return (
        f'avg_over_time((sum(rate(container_cpu_usage_seconds_total{{namespace="{q(ns)}", pod=~"{pods}", {CADVISOR}}}'
        f"[{rate_w}])))[{window_s}s:{step}])"
    )


def window_avg(expr: str, window_s: int, step: str) -> str:
    """Average of an instant expression over the window (steps without data are skipped)."""
    return f"avg_over_time(({expr})[{window_s}s:{step}])"


def window_count(expr: str, window_s: int, step: str) -> str:
    """Number of steps in the window where the expression had data (coverage)."""
    return f"count_over_time(({expr})[{window_s}s:{step}])"


def memory_per_pod_avg(ns: str, pods: str, window_s: int) -> str:
    """Average working-set bytes per pod (all app containers summed) over the window."""
    return (
        "avg(sum by (pod) (max by (pod, container) (avg_over_time("
        f'container_memory_working_set_bytes{{namespace="{q(ns)}", pod=~"{pods}", {CADVISOR}}}[{window_s}s]))))'
    )


def memory_per_pod_quantile(ns: str, pods: str, window_s: int, step: str, quantile: float) -> str:
    return (
        f"quantile_over_time({quantile}, (max(sum by (pod) ("
        f'container_memory_working_set_bytes{{namespace="{q(ns)}", pod=~"{pods}", {CADVISOR}}})))'
        f"[{window_s}s:{step}])"
    )


def memory_per_pod_peak(ns: str, pods: str, window_s: int, step: str) -> str:
    return (
        "max_over_time((max(sum by (pod) ("
        f'container_memory_working_set_bytes{{namespace="{q(ns)}", pod=~"{pods}", {CADVISOR}}})))'
        f"[{window_s}s:{step}])"
    )


def cpu_per_pod_quantile(ns: str, pods: str, window_s: int, step: str, rate_w: str, quantile: float) -> str:
    return (
        f"quantile_over_time({quantile}, (max(sum by (pod) (rate("
        f'container_cpu_usage_seconds_total{{namespace="{q(ns)}", pod=~"{pods}", {CADVISOR}}}[{rate_w}]))))'
        f"[{window_s}s:{step}])"
    )


def cpu_per_pod_peak(ns: str, pods: str, window_s: int, step: str, rate_w: str) -> str:
    return (
        "max_over_time((max(sum by (pod) (rate("
        f'container_cpu_usage_seconds_total{{namespace="{q(ns)}", pod=~"{pods}", {CADVISOR}}}[{rate_w}]))))'
        f"[{window_s}s:{step}])"
    )


def throttling_ratio(ns: str, pods: str, window_s: int, step: str, rate_w: str) -> str:
    sel = f'namespace="{q(ns)}", pod=~"{pods}", {CADVISOR}'
    inner = (
        f"sum(rate(container_cpu_cfs_throttled_periods_total{{{sel}}}[{rate_w}]))"
        f" / sum(rate(container_cpu_cfs_periods_total{{{sel}}}[{rate_w}]))"
    )
    return window_avg(inner, window_s, step)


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
    parts = []
    if namespaces and namespaces != ["*"]:
        parts.append(f'namespace=~"^({"|".join(rx(n) for n in namespaces)})$"')
    if exclude:
        parts.append(f'namespace!~"^({"|".join(rx(n) for n in exclude)})$"')
    return ", ".join(parts) or 'namespace!=""'


def by_deployment(inner_per_pod: str, ns_sel: str) -> str:
    """Attach `deployment` to a per-(namespace,pod) expression and sum by (namespace, deployment)."""
    return (
        f"sum by (namespace, deployment) (({inner_per_pod})"
        f" * on (namespace, pod) group_left (deployment) {pod_deployment(ns_sel)})"
    )


def dep_cpu_usage_avg(ns_sel: str, window_s: int, step: str, rate_w: str) -> str:
    per_pod = (
        f"sum by (namespace, pod) (rate(container_cpu_usage_seconds_total{{{ns_sel}, {CADVISOR}}}[{rate_w}]))"
    )
    return f"avg_over_time(({by_deployment(per_pod, ns_sel)})[{window_s}s:{step}])"


def dep_cpu_usage_quantile(ns_sel: str, window_s: int, step: str, rate_w: str, quantile: float) -> str:
    per_pod = (
        f"sum by (namespace, pod) (rate(container_cpu_usage_seconds_total{{{ns_sel}, {CADVISOR}}}[{rate_w}]))"
    )
    return f"quantile_over_time({quantile}, ({by_deployment(per_pod, ns_sel)})[{window_s}s:{step}])"


def dep_mem_usage_avg(ns_sel: str, window_s: int, step: str) -> str:
    per_pod = f"sum by (namespace, pod) (container_memory_working_set_bytes{{{ns_sel}, {CADVISOR}}})"
    return f"avg_over_time(({by_deployment(per_pod, ns_sel)})[{window_s}s:{step}])"


def dep_mem_usage_quantile(ns_sel: str, window_s: int, step: str, quantile: float) -> str:
    per_pod = f"sum by (namespace, pod) (container_memory_working_set_bytes{{{ns_sel}, {CADVISOR}}})"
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


def rec_cpu_per_request(ns_sel: str, interval_s: int) -> str:
    """CPU core-seconds per request (traffic-normalized)."""
    return _rec_avg("deploy_impact:deployment_cpu_per_request:ratio", ns_sel, interval_s)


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
