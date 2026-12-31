"""PVC fill forecast. kind has no kubelet_volume_stats, so the result says so instead of guessing."""


def run(sdk, inputs):
    ns, horizon = sdk.namespace, int(inputs.get("horizon_s", 7 * 86400))
    used = sdk.prom.query(
        f'max by (persistentvolumeclaim) (deploy_impact:pvc_used:ratio{{namespace="{ns}"}})'
    )
    pred = sdk.prom.query(
        "max by (persistentvolumeclaim) (predict_linear("
        f'deploy_impact:pvc_used:ratio{{namespace="{ns}"}}[6h], {horizon}))'
    )
    p = {r["labels"].get("persistentvolumeclaim"): r["value"] for r in pred}
    rows = [
        {
            "pvc": r["labels"].get("persistentvolumeclaim"),
            "used_ratio": r["value"],
            "predicted_ratio_at_horizon": p.get(r["labels"].get("persistentvolumeclaim")),
        }
        for r in used
    ]
    return {
        "horizon_s": horizon,
        "pvcs": rows,
        "note": None if used else "no kubelet_volume_stats for this namespace (absent on kind)",
    }


if __name__ == "__main__":
    import deploy_impact_sdk as sdk

    sdk.emit(run(sdk, sdk.inputs))
