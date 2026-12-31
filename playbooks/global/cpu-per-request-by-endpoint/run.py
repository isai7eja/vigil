"""Per-endpoint traffic and latency (if the app exposes http_request_duration_seconds) and CPU per request."""


def run(sdk, inputs):
    ns, dep = sdk.namespace, inputs["deployment"]
    cpr = sdk.prom.query(
        f'sum(deploy_impact:deployment_cpu_per_request:ratio{{namespace="{ns}", deployment="{dep}"}}) * 1000'
    )
    rps = sdk.prom.query(f'sum by (path) (rate(http_request_duration_seconds_count{{namespace="{ns}"}}[5m]))')
    p95 = sdk.prom.query(
        "histogram_quantile(0.95, sum by (path, le) "
        f'(rate(http_request_duration_seconds_bucket{{namespace="{ns}"}}[5m])))'
    )
    lat = {r["labels"].get("path"): r["value"] for r in p95}
    endpoints = [
        {"path": r["labels"].get("path"), "rps": r["value"], "p95_s": lat.get(r["labels"].get("path"))}
        for r in rps
    ]
    return {
        "cpu_per_request_ms": cpr[0]["value"] if cpr else None,
        "endpoints": sorted(endpoints, key=lambda e: -(e["rps"] or 0)),
        "note": None if rps else "app exposes no per-path histogram",
    }


if __name__ == "__main__":
    import deploy_impact_sdk as sdk

    sdk.emit(run(sdk, sdk.inputs))
