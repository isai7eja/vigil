"""OOM timeline: which containers were OOMKilled, how often they restarted, and how close memory is to the limit."""


def run(sdk, inputs):
    ns, window = sdk.namespace, int(inputs.get("window_s", 3600))
    oom = sdk.prom.query(
        f'max by (pod, container) (kube_pod_container_status_last_terminated_reason{{namespace="{ns}", reason="OOMKilled"}})'
    )
    restarts = sdk.prom.query(
        f'sum by (pod, container) (increase(kube_pod_container_status_restarts_total{{namespace="{ns}"}}[{window}s]))'
    )
    ws = sdk.prom.query(
        "max by (pod, container) (container_memory_working_set_bytes"
        f'{{namespace="{ns}", container!="", container!="POD"}})'
    )
    lim = sdk.prom.query(
        f'max by (pod, container) (kube_pod_container_resource_limits{{namespace="{ns}", resource="memory"}})'
    )

    def m(rows):
        return {(r["labels"].get("pod"), r["labels"].get("container")): r["value"] for r in rows}

    o, rs, w, lm = m(oom), m(restarts), m(ws), m(lim)
    pods = sorted(set(rs) | set(o))
    rows = [
        {
            "pod": p,
            "container": c,
            "last_reason": "OOMKilled" if o.get((p, c)) else None,
            "restarts_in_window": rs.get((p, c)),
            "working_set_bytes": w.get((p, c)),
            "limit_bytes": lm.get((p, c)),
        }
        for p, c in pods
    ]
    evs = [
        e
        for e in sdk.events.list(window)
        if e.get("reason") in ("OOMKilling", "BackOff", "Killing", "Unhealthy")
    ]
    return {"containers": rows, "events": evs[-50:]}


if __name__ == "__main__":
    import deploy_impact_sdk as sdk

    sdk.emit(run(sdk, sdk.inputs))
