"""OOM timeline: which containers were OOMKilled, how often they restarted, and how close memory is to the limit.

Scoped to the Deployment through `deploy_impact:pod_deployment:info`; memory is the recorded working set
(`deploy_impact:container_memory_working_set:bytes`, already max by container).
"""

MIN_WINDOW_S = 300
MAX_WINDOW_S = 7 * 86400
DEFAULT_WINDOW_S = 3600
OOM_EVENT_REASONS = ("OOMKilling", "BackOff", "Killing", "Unhealthy")
MAX_EVENTS = 50


def run(sdk, inputs):
    ns, dep = sdk.namespace, inputs["deployment"]
    window = int(inputs.get("window_s", DEFAULT_WINDOW_S))
    if not MIN_WINDOW_S <= window <= MAX_WINDOW_S:
        raise ValueError(f"window_s must be between {MIN_WINDOW_S} and {MAX_WINDOW_S}")
    join = f' * on (namespace, pod) group_left (deployment) deploy_impact:pod_deployment:info{{namespace="{ns}", deployment="{dep}"}}'
    by = "max by (namespace, pod, container)"
    oom = sdk.prom.query(
        f'{by} (kube_pod_container_status_last_terminated_reason{{namespace="{ns}", reason="OOMKilled"}}{join})'
    )
    restarts = sdk.prom.query(
        f'sum by (namespace, pod, container) (increase(kube_pod_container_status_restarts_total{{namespace="{ns}"}}[{window}s]){join})'
    )
    ws = sdk.prom.query(
        f'{by} (deploy_impact:container_memory_working_set:bytes{{namespace="{ns}", deployment="{dep}"}})'
    )
    lim = sdk.prom.query(
        f'{by} (kube_pod_container_resource_limits{{namespace="{ns}", resource="memory"}}{join})'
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
    evs = [e for e in sdk.events.list(window) if e.get("reason") in OOM_EVENT_REASONS]
    return {"containers": rows, "events": evs[-MAX_EVENTS:]}


if __name__ == "__main__":
    import deploy_impact_sdk as sdk

    sdk.emit(run(sdk, sdk.inputs))
