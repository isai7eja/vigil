"""Re-run the current evidence validator on stored investigations, offline (no agent, no cluster).

Usage: uv run python dev/revalidate-investigations.py JOB_ID_PREFIX... [--root DIR]
Evidence numbers are re-derived from the stored results with today's rules (PromQL: per-series summary only;
notes and ad-hoc scripts not citable), so old runs can be compared with validator changes.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from deploy_impact.tools.evidence import Evidence, numbers_in
from deploy_impact.tools.findings import FindingsIn, brief_backing, validate_findings
from deploy_impact.tools.promql_guard import has_value_literals

NOT_CITABLE = {"app_notes", "adhoc_script", "note"}
SUMMARY_KEYS = ("first", "last", "min", "max", "mean")


def load(d: Path, run_id: str) -> dict[str, Evidence]:
    out = {}
    for f in sorted((d / "evidence").glob("ev_*.json")):
        if f.name.endswith(".result.json"):
            continue
        e = json.loads(f.read_text())
        if e["run_id"] != run_id:
            continue
        res = json.loads(f.with_name(f.stem + ".result.json").read_text())
        e["citable"] = e["kind"] not in NOT_CITABLE
        if e["kind"] == "promql_range":
            e["numbers"] = [float(x[k]) for x in res.get("summary", []) for k in SUMMARY_KEYS]
            e["citable"] = not has_value_literals(e["params"]["query"])
        elif e["numbers"]:  # tools that record numbers=[] (git, charts) stay empty
            e["numbers"] = numbers_in(res)
        out[e["id"]] = Evidence.model_validate(e)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("jobs", nargs="+")
    ap.add_argument("--root", default="artifacts/kind-deploy-impact/demo/podinfo/investigations")
    ap.add_argument("--tolerance", type=float, default=0.01)
    ap.add_argument("--exempt-max-int", type=int, default=10)
    a = ap.parse_args()
    for job in a.jobs:
        d = next(Path(a.root).glob(job + "*"))
        sub = json.loads((d / "submitted_findings.json").read_text())
        run_id = sub.pop("run_id")
        old = json.loads((d / "findings.json").read_text())
        nums, links = brief_backing(json.loads((d / "brief.json").read_text()))
        v = validate_findings(FindingsIn.model_validate(sub), load(d, run_id), nums, links, a.tolerance,
                              a.exempt_max_int)  # fmt: skip
        print(f"== {d.name} run {run_id}: {len(sub['findings'])} findings submitted")
        print(f"   at the time: kept {len(old['findings'])}, dropped {len(old['dropped'])}")
        print(f"   now:         kept {len(v.findings)}, dropped {len(v.dropped)}")
        for x in v.dropped:
            print(f"   - {x.item[:110]} | {'; '.join(x.reasons)[:200]}")


if __name__ == "__main__":
    main()
