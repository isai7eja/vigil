"""Throttling vs limits per container (recorded series; limits from kube-state-metrics)."""


def run(sdk, inputs):
    ns, dep = sdk.namespace, inputs["deployment"]
    sel = f'namespace="{ns}", deployment="{dep}"'
    thr = sdk.prom.query(f"max by (pod, container) (deploy_impact:container_throttling:ratio5m{{{sel}}})")
    cpu = sdk.prom.query(f"max by (pod, container) (deploy_impact:container_cpu:rate5m{{{sel}}})")
    lim = sdk.prom.query(
        f'max by (pod, container) (kube_pod_container_resource_limits{{namespace="{ns}", resource="cpu"}})'
    )

    def key(r):
        return (r["labels"].get("pod"), r["labels"].get("container"))

    c, lm = {key(r): r["value"] for r in cpu}, {key(r): r["value"] for r in lim}
    rows = [
        {
            "pod": k[0],
            "container": k[1],
            "throttled_ratio": r["value"],
            "cpu_cores": c.get(k),
            "limit_cores": lm.get(k),
        }
        for r in thr
        for k in [key(r)]
    ]
    return {"containers": sorted(rows, key=lambda x: -(x["throttled_ratio"] or 0))}


if __name__ == "__main__":
    import deploy_impact_sdk as sdk

    sdk.emit(run(sdk, sdk.inputs))
