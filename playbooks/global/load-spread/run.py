"""Load spread across replicas: one hot pod, more traffic, or costlier requests (recorded series only).

- one_hot_pod: within the pods of one image (a rollout mixes versions), the busiest pod uses more than
  `hot_pod_ratio` × the median pod (uneven load balancing, sticky sessions, a hot key, one bad node);
- more_traffic: requests rose by more than `change_pct` % vs `compare_offset` ago (default: same time last
  week) while CPU per request did not;
- costlier_requests: CPU per request rose by more than `change_pct` % (code, a dependency or the node);
- insufficient_data: request rate now or before below `min_rps`; inconclusive: none of the above.
"""

import re
from collections import Counter
from statistics import median

NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")
OFFSET = re.compile(r"^\d+[smhdw]$")


def _one(rows):
    return rows[0]["value"] if rows else None


def _pct(now, before):
    return None if now is None or not before else (now - before) / before * 100


def run(sdk, inputs):
    ns, dep, off = sdk.namespace, inputs["deployment"], inputs.get("compare_offset", "1w")
    if not (NAME.match(ns) and NAME.match(dep) and OFFSET.match(off)):
        raise ValueError("deployment must be a Kubernetes name and compare_offset like 1h / 1w")
    hot, change = float(inputs.get("hot_pod_ratio", 2.0)), float(inputs.get("change_pct", 20))
    min_rps = float(inputs.get("min_rps", 0.1))
    sel = f'namespace="{ns}", deployment="{dep}"'
    cpu = sdk.prom.query(f"sum by (namespace, pod) (deploy_impact:container_cpu:rate5m{{{sel}}})")
    mem = sdk.prom.query(
        f"sum by (namespace, pod) (deploy_impact:container_memory_working_set:bytes{{{sel}}})"
    )
    img = sdk.prom.query(f"count by (namespace, pod, image) (deploy_impact:container_cpu:rate5m{{{sel}}})")
    m = {r["labels"].get("pod"): r["value"] for r in mem}
    images = {}
    for r in img:  # every image a pod runs (sidecars included); the pod's version is the set
        images.setdefault(r["labels"].get("pod"), set()).add(r["labels"].get("image"))
    pods = sorted(
        (
            {
                "pod": r["labels"].get("pod"),
                "images": sorted(images.get(r["labels"].get("pod"), ())),
                "cpu_cores": r["value"],
                "memory_bytes": m.get(r["labels"].get("pod")),
            }
            for r in cpu
        ),
        key=lambda p: -(p["cpu_cores"] or 0),
    )
    versions = Counter(tuple(p["images"]) for p in pods)
    main = versions.most_common(1)[0][0] if versions else ()
    values = [p["cpu_cores"] for p in pods if tuple(p["images"]) == main and p["cpu_cores"] is not None]
    med = median(values) if values else None
    spread = {
        "pods": len(pods),
        "versions": len(versions),
        "pods_compared": len(values),
        "max_cpu_cores": max(values) if values else None,
        "median_cpu_cores": med,
        "max_over_median": (max(values) / med) if values and med else None,
    }
    rps = f"deploy_impact:deployment_requests:rate5m{{{sel}}}"
    cpr = f"deploy_impact:deployment_cpu_per_request:ratio{{{sel}}}"
    traffic = {
        "compare_offset": off,
        "requests_per_s": _one(sdk.prom.query(f"sum by (namespace, deployment) ({rps})")),
        "requests_per_s_before": _one(sdk.prom.query(f"sum by (namespace, deployment) ({rps} offset {off})")),
        "cpu_per_request": _one(sdk.prom.query(f"max by (namespace, deployment) ({cpr})")),
        "cpu_per_request_before": _one(
            sdk.prom.query(f"max by (namespace, deployment) ({cpr} offset {off})")
        ),
    }
    rps_pct = _pct(traffic["requests_per_s"], traffic["requests_per_s_before"])
    cpr_pct = _pct(traffic["cpu_per_request"], traffic["cpu_per_request_before"])
    enough = all((traffic[k] or 0) >= min_rps for k in ("requests_per_s", "requests_per_s_before"))
    if len(values) > 1 and spread["max_over_median"] and spread["max_over_median"] > hot:
        pattern = "one_hot_pod"
    elif not enough:
        pattern = "insufficient_data"
    elif cpr_pct is not None and cpr_pct > change:
        pattern = "costlier_requests"
    elif rps_pct is not None and rps_pct > change and (cpr_pct is None or abs(cpr_pct) <= change):
        pattern = "more_traffic"
    else:
        pattern = "inconclusive"
    return {
        "pods": pods,
        "spread": spread,
        "traffic": traffic,
        "requests_change_pct": rps_pct,
        "cpu_per_request_change_pct": cpr_pct,
        "pattern": pattern,
    }


if __name__ == "__main__":
    import deploy_impact_sdk as sdk

    sdk.emit(run(sdk, sdk.inputs))
