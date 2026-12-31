"""Per-endpoint traffic and latency (if the app exposes http_request_duration_seconds) and CPU per request.

Pods are mapped to the Deployment with the recorded `deploy_impact:pod_deployment:info` join (kube_pod_owner →
kube_replicaset_owner), never by pod-name prefix. p95 is only reported for paths with traffic.
"""

MS_PER_S = 1000


def run(sdk, inputs):
    ns, dep = sdk.namespace, inputs["deployment"]
    owner = f'deploy_impact:pod_deployment:info{{namespace="{ns}", deployment="{dep}"}}'
    cpr = sdk.prom.query(
        f'max by (namespace, deployment) (deploy_impact:deployment_cpu_per_request:ratio{{namespace="{ns}", deployment="{dep}"}})'
    )
    rate_count = (
        f'rate(http_request_duration_seconds_count{{namespace="{ns}"}}[5m])'
        f" * on (namespace, pod) group_left (deployment) {owner}"
    )
    rps = sdk.prom.query(f"sum by (namespace, path) ({rate_count})")
    p95 = sdk.prom.query(
        "histogram_quantile(0.95, sum by (namespace, path, le) ("
        f'rate(http_request_duration_seconds_bucket{{namespace="{ns}"}}[5m])'
        f" * on (namespace, pod) group_left (deployment) {owner}))"
        f" and on (namespace, path) (sum by (namespace, path) ({rate_count}) > 0)"
    )
    lat = {r["labels"].get("path"): r["value"] for r in p95}
    endpoints = [
        {"path": r["labels"].get("path"), "rps": r["value"], "p95_s": lat.get(r["labels"].get("path"))}
        for r in rps
    ]
    return {
        "cpu_per_request_ms": cpr[0]["value"] * MS_PER_S if cpr else None,
        "endpoints": sorted(endpoints, key=lambda e: -(e["rps"] or 0)),
        "note": None if rps else "app exposes no per-path histogram",
    }


if __name__ == "__main__":
    import deploy_impact_sdk as sdk

    sdk.emit(run(sdk, sdk.inputs))
