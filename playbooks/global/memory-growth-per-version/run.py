"""Memory per image and its growth rate. PromQL computes every number (deriv over 30m)."""


def run(sdk, inputs):
    ns, dep = sdk.namespace, inputs["deployment"]
    sel = f'namespace="{ns}", deployment="{dep}"'
    last = sdk.prom.query(f"sum by (image) (deploy_impact:container_memory_working_set:bytes{{{sel}}})")
    growth = sdk.prom.query(
        f"sum by (image) (deriv(deploy_impact:container_memory_working_set:bytes{{{sel}}}[30m]))"
    )
    pods = sdk.prom.query(f"count by (image) (deploy_impact:container_memory_working_set:bytes{{{sel}}})")
    g = {r["labels"].get("image"): r["value"] for r in growth}
    p = {r["labels"].get("image"): r["value"] for r in pods}
    per_image = [
        {
            "image": r["labels"].get("image"),
            "last_bytes": r["value"],
            "growth_bytes_per_s": g.get(r["labels"].get("image")),
            "pods": p.get(r["labels"].get("image")),
        }
        for r in last
    ]
    return {"per_image": sorted(per_image, key=lambda x: x["image"] or "")}


if __name__ == "__main__":
    import deploy_impact_sdk as sdk

    sdk.emit(run(sdk, sdk.inputs))
