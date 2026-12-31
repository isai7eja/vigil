"""CLI: manual runs (`check`, `report`) and service processes (`serve api|scheduler|worker|collector`)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from deploy_impact.config import Config, ConfigError, load_config, parse_duration

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from deploy_impact.metrics.source import MetricsSource


def _metrics(cfg: Config, args: argparse.Namespace) -> MetricsSource:
    from deploy_impact.metrics.source import FixtureSource, PrometheusSource, RecordingSource

    if getattr(args, "fixture", None):
        return FixtureSource(Path(args.fixture))
    src = PrometheusSource(
        args.prometheus or os.environ.get("PROMETHEUS_URL") or cfg.metrics.url, cfg.metrics.timeout_s
    )
    if getattr(args, "record", None):
        return RecordingSource(src, Path(args.record))
    return src


def _parse_time(s: str | None) -> datetime:
    if not s:
        return datetime.now(UTC)
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def cmd_check(args: argparse.Namespace) -> int:
    from deploy_impact.detector.review import Analyzer, DeployTarget
    from deploy_impact.publish.narrator import make_narrator
    from deploy_impact.vcs.gitrefs import code_changes

    cfg = load_config(args.config)
    ns, dep = args.deployment.split("/", 1)
    now = _parse_time(args.at)
    if args.old_image and args.new_image and args.started_at and args.completed_at:
        t = DeployTarget(
            ns,
            dep,
            args.old_image,
            args.new_image,
            _parse_time(args.started_at),
            _parse_time(args.completed_at),
        )
    else:
        from deploy_impact.cluster.k8s import load_kube, rollout_info

        load_kube()
        ri = rollout_info(ns, dep)
        if not ri.completed_at:
            print(f"rollout of {ns}/{dep} not complete yet", file=sys.stderr)
            return 2
        t = DeployTarget(ns, dep, ri.old_image, ri.new_image, ri.started_at, ri.completed_at)
    a = Analyzer(cfg, _metrics(cfg, args)).analyze_deploy(
        t, parse_duration(args.window), now, final=args.final
    )
    d = a.to_dict()
    d["code_changes"] = code_changes(cfg, t.old_image, t.new_image)
    text = make_narrator(args.narrator or cfg.narrator, cfg.narrator_model).narrate(d)
    if args.json_only:
        print(json.dumps(d, indent=1, default=str))
    else:
        print(json.dumps(d, indent=1, default=str))
        print("\n" + text)
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    from deploy_impact.checks.periodic import PeriodicReporter
    from deploy_impact.publish.narrator import make_narrator

    cfg = load_config(args.config)
    rep_cfg = cfg.report(args.name) if args.name else None
    namespaces = [args.namespace] if args.namespace else (rep_cfg.scope.namespaces if rep_cfg else ["*"])
    window = args.window or (rep_cfg.window if rep_cfg else "24h")
    checks = rep_cfg.checks if rep_cfg else None
    from deploy_impact.artifacts.store import FilesystemArtifactStore
    from deploy_impact.store.db import Store

    # Store-backed sections (verdicts, investigations, events) need the DB; without it they report nothing.
    db = os.environ.get("DATABASE_URL")
    store = Store(db) if db else None
    artifacts = FilesystemArtifactStore(cfg.artifacts.root)
    r = PeriodicReporter(cfg, _metrics(cfg, args), store=store, artifacts=artifacts).run(
        name=args.name or "adhoc-report",
        namespaces=namespaces,
        window_s=parse_duration(window),
        now=_parse_time(args.at),
        checks=checks,
    )
    print(json.dumps(r, indent=1, default=str))
    print("\n" + make_narrator(args.narrator or cfg.narrator, cfg.narrator_model).narrate(r))
    return 0


def cmd_noise(args: argparse.Namespace) -> int:
    """Noise baseline: split the last N hours into slices, compute per-slice metrics for an unchanged
    deployment, print mean / std-dev and the threshold rule max(3 × std-dev%, floor)."""
    import statistics
    from datetime import timedelta

    from deploy_impact.detector.review import Analyzer, DeployTarget

    cfg = load_config(args.config)
    ns, dep = args.deployment.split("/", 1)
    an = Analyzer(cfg, _metrics(cfg, args))
    end = _parse_time(args.at)
    slice_s = parse_duration(args.slice)
    n = int(parse_duration(args.span) / slice_s)
    t = DeployTarget(ns, dep, None, "", end, end)
    rows: list[dict[str, Any]] = []
    for i in range(n, 0, -1):
        a, b = end - timedelta(seconds=i * slice_s), end - timedelta(seconds=(i - 1) * slice_s)
        w = an.window_stats("slice", t, None, a, b)
        if w.pods:
            rows.append(
                {
                    "start": a.isoformat(),
                    **{
                        k: getattr(w, k)
                        for k in (
                            "cpu_ms_per_request",
                            "memory_per_pod_mib",
                            "latency_p95_ms",
                            "error_rate_pct",
                            "rps",
                        )
                    },
                }
            )
    floors = {
        "cpu_ms_per_request": cfg.thresholds.cpu_per_request_pct,
        "memory_per_pod_mib": cfg.thresholds.memory_per_pod_pct,
        "latency_p95_ms": cfg.thresholds.latency_p95_pct,
    }
    summary: dict[str, dict[str, float]] = {}
    for k in ("cpu_ms_per_request", "memory_per_pod_mib", "latency_p95_ms", "error_rate_pct"):
        vals = [r[k] for r in rows if r[k] is not None]
        if len(vals) < 2:
            continue
        mean, sd = statistics.fmean(vals), statistics.stdev(vals)
        if k == "error_rate_pct":
            summary[k] = {
                "mean": round(mean, 3),
                "stdev_pp": round(sd, 3),
                "threshold_pp": round(max(3 * sd, cfg.thresholds.error_rate_pp), 2),
            }
        else:
            sd_pct = 100 * sd / mean if mean else 0.0
            summary[k] = {
                "mean": round(mean, 4),
                "stdev_pct": round(sd_pct, 2),
                "threshold_pct": round(max(3 * sd_pct, floors[k]), 1),
            }
    print(
        json.dumps(
            {
                "slices": len(rows),
                "slice": args.slice,
                "summary": summary,
                "rows": rows if args.rows else None,
            },
            indent=1,
        )
    )
    return 0


class _MemoryKV:
    """Streak state for one-off CLI scans (no database): each run starts with empty streaks."""

    def __init__(self) -> None:
        self.d: dict[str, dict[str, Any]] = {}

    def kv_get(self, key: str) -> dict[str, Any] | None:
        return self.d.get(key)

    def kv_set(self, key: str, value: dict[str, Any]) -> None:
        self.d[key] = value


def cmd_scan(args: argparse.Namespace) -> int:
    """One scan, printed as JSON. Streaks start empty, so `--repeat N` simulates N consecutive scans."""
    from datetime import timedelta

    from deploy_impact.cluster.annotations import AppDirectory
    from deploy_impact.detector.scan import Scanner

    cfg = load_config(args.config)
    now = _parse_time(args.at)
    scanner = Scanner(cfg, _metrics(cfg, args), _MemoryKV(), AppDirectory(lambda: {}))
    step = timedelta(seconds=parse_duration(cfg.scan.interval))
    result = None
    for i in range(args.repeat):
        result = scanner.run(now - step * (args.repeat - 1 - i))
    assert result is not None  # argparse enforces repeat >= 1
    print(json.dumps(result.summary(), indent=1, default=str))
    return 0


def cmd_verify_rules(args: argparse.Namespace) -> int:
    """Recorded deploy_impact:* series vs the raw queries they replace; exit 1 if any differ by > tolerance."""
    from deploy_impact.metrics import queries as Q

    cfg = load_config(args.config)
    m = _metrics(cfg, args)
    asked = _parse_time(args.at)
    evals = m.query(Q.RULE_EVAL_TIME, asked)
    if not evals:
        print("no deploy_impact:* series yet (rules not loaded?)", file=sys.stderr)
        return 1
    now = datetime.fromtimestamp(evals[0].value, UTC)  # instant of the last rule evaluation
    # an explicit plain name may be an excluded one (checking our own rules there is fine); a glob keeps the
    # config's exclusions so it cannot widen the scope past them
    globbed = not args.namespace or any(c in n for n in args.namespace for c in "*?")
    sel = Q.ns_selector(args.namespace or ["*"], cfg.exclude_namespaces if globbed else [])
    rows, worst = [], 0.0
    for name, (raw_q, rec_q) in Q.rule_equivalence(sel).items():
        raw = {(s.labels.get("namespace"), s.labels.get("deployment")): s.value for s in m.query(raw_q, now)}
        rec = {(s.labels.get("namespace"), s.labels.get("deployment")): s.value for s in m.query(rec_q, now)}
        for key in sorted(set(raw) | set(rec), key=str):
            a, b = raw.get(key), rec.get(key)
            diff = (
                None
                if a is None or b is None
                else (0.0 if a == b == 0 else 100 * abs(a - b) / max(abs(a), abs(b)))
            )
            worst = max(worst, 100.0 if diff is None else diff)
            rows.append(
                {"check": name, "deployment": f"{key[0]}/{key[1]}", "raw": a, "recorded": b, "diff_pct": diff}
            )
    ok = worst <= args.tolerance_pct
    out = {"ok": ok, "evaluated_at": now.isoformat(), "worst_diff_pct": round(worst, 3), "rows": rows}
    print(json.dumps(out, indent=1))
    return 0 if ok else 1


def cmd_discover(args: argparse.Namespace) -> int:
    """Write environment + app profiles once (and print them)."""
    from deploy_impact.cluster.annotations import AppDirectory
    from deploy_impact.discovery.profiles import ProfileStore, refresh

    cfg = load_config(args.config)
    store = ProfileStore(args.out or cfg.artifacts.profiles_root)
    if args.annotations:
        from deploy_impact.cluster.k8s import load_kube

        load_kube()
    apps = AppDirectory() if args.annotations else AppDirectory(lambda: {})
    m = _metrics(cfg, args)
    live = getattr(m, "inner", m)  # RecordingSource wraps the live source
    retention = live.runtime_retention_seconds() if hasattr(live, "runtime_retention_seconds") else None
    refs = refresh(
        cfg, m, store, apps, _parse_time(args.at), event_source=args.event_source, retention_s=retention
    )
    print(json.dumps({r: store.read(r) for r in refs}, indent=1))
    return 0


def cmd_tools(args: argparse.Namespace) -> int:
    """MCP tool server for one investigation run (started by the agent harness over stdio)."""
    from deploy_impact.tools.server import serve

    serve(Path(args.run))
    return 0


def cmd_investigate(args: argparse.Namespace) -> int:
    """Investigation worker: claims queued investigations from the shared DB and runs the agent on them.

    Runs as the read-only agent identity only: the configured agent kubeconfig (laptop) or the pod's
    ServiceAccount when the pod runs as `deploy-impact-agent` (in-cluster). While the runner cannot run here
    (no CLI, no API key) it claims nothing, so queued jobs wait instead of failing.
    """
    import socket
    import time
    from dataclasses import asdict

    from deploy_impact.artifacts.store import FilesystemArtifactStore
    from deploy_impact.harness.investigate import Endpoints, Investigator, file_publisher
    from deploy_impact.harness.runner import make_runner
    from deploy_impact.store.db import Store
    from deploy_impact.tools.kube import AgentIdentityMissing, agent_api_client, agent_kubeconfig
    from deploy_impact.tools.selfcheck import SelfCheckResult, run_selfcheck

    cfg = load_config(args.config)
    try:
        kc = agent_kubeconfig(
            cfg.investigations.agent_kubeconfig or os.environ.get("DEPLOY_IMPACT_AGENT_KUBECONFIG")
        )
    except AgentIdentityMissing as e:
        print(str(e), file=sys.stderr)
        return 2
    prof = Path(cfg.artifacts.profiles_root) / cfg.cluster  # the self-check covers every profiled namespace
    profiled = (
        {p.name for p in prof.iterdir() if p.is_dir() and not p.name.startswith("_")}
        if prof.is_dir()
        else set()
    )
    namespaces = sorted(profiled | {"deploy-impact"})

    def selfcheck() -> SelfCheckResult:
        return run_selfcheck(agent_api_client(kc), namespaces)

    first = selfcheck()
    print(json.dumps({"selfcheck": asdict(first), "identity": kc or "in-cluster ServiceAccount"}), flush=True)
    if args.selfcheck:
        return 0 if first.ok else 1
    db = os.environ.get("DATABASE_URL")
    if not db:
        print("DATABASE_URL is required", file=sys.stderr)
        return 2
    artifacts = FilesystemArtifactStore(cfg.artifacts.root)
    runner = make_runner(cfg, args.config)
    inv = Investigator(
        cfg,
        Store(db),
        artifacts,
        runner,
        Endpoints(db, args.prometheus or cfg.metrics.url, args.config),
        selfcheck=selfcheck,
        publish=file_publisher(cfg, artifacts, Store(db)),
    )
    owner = f"investigator@{socket.gethostname()}"
    told: str | None = None
    while True:
        reason = runner.unavailable()
        if reason is not None:
            if reason != told:
                log.warning("not claiming investigations: %s", reason)
                told = reason
            if args.once:
                return 3
            time.sleep(args.poll_s)
            continue
        job = inv.run_once(owner)
        if job is not None:
            print(json.dumps({"job": job.id, "state": job.state, "error": job.error}), flush=True)
            continue
        if args.once:
            return 0
        time.sleep(args.poll_s)


def cmd_serve(args: argparse.Namespace) -> int:
    from deploy_impact import service

    return service.run(args.process, args.config)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    for noisy in ("httpx", "alembic", "kubernetes.client.rest"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    p = argparse.ArgumentParser(prog="deploy-impact")
    p.add_argument("--config", default=os.environ.get("DEPLOY_IMPACT_CONFIG", "config/tasks.yaml"))
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="compare old vs new version of one deployment")
    c.add_argument("--deployment", required=True, help="namespace/name")
    c.add_argument("--window", default="1h")
    c.add_argument("--at", help="evaluation time (ISO 8601), default now")
    c.add_argument("--old-image")
    c.add_argument("--new-image")
    c.add_argument("--started-at")
    c.add_argument("--completed-at")
    c.add_argument("--final", action="store_true", help="include right-sizing")
    c.add_argument("--json-only", action="store_true")
    for x in (c,):
        x.add_argument("--prometheus")
        x.add_argument("--record", help="save every query response to this fixture file")
        x.add_argument("--fixture", help="replay responses from this fixture file")
        x.add_argument("--narrator", choices=["template", "claude_code", "api"])
    c.set_defaults(fn=cmd_check)

    r = sub.add_parser("report", help="periodic health report for a scope")
    r.add_argument("--namespace")
    r.add_argument("--name", help="periodic report name from config")
    r.add_argument("--window")
    r.add_argument("--at")
    r.add_argument("--prometheus")
    r.add_argument("--record")
    r.add_argument("--fixture")
    r.add_argument("--narrator", choices=["template", "claude_code", "api"])
    r.set_defaults(fn=cmd_report)

    nz = sub.add_parser("noise", help="noise baseline for an unchanged deployment")
    nz.add_argument("--deployment", required=True)
    nz.add_argument("--span", default="24h")
    nz.add_argument("--slice", default="1h")
    nz.add_argument("--at")
    nz.add_argument("--rows", action="store_true")
    nz.add_argument("--prometheus")
    nz.add_argument("--fixture")
    nz.add_argument("--record")
    nz.set_defaults(fn=cmd_noise)

    sc = sub.add_parser("scan", help="one continuous-scan pass (dry run: no flags dispatched)")
    sc.add_argument("--at")
    sc.add_argument("--repeat", type=int, default=1, choices=range(1, 13), metavar="N")
    sc.add_argument("--prometheus")
    sc.add_argument("--fixture")
    sc.add_argument("--record")
    sc.set_defaults(fn=cmd_scan)

    iv = sub.add_parser("investigate", help="investigation worker (runs as the read-only agent identity)")
    iv.add_argument("--once", action="store_true", help="drain the queue and exit")
    iv.add_argument(
        "--selfcheck", action="store_true", help="only check the agent identity; exit 1 if not read-only"
    )
    iv.add_argument("--poll-s", type=int, default=30)
    iv.add_argument("--prometheus")
    iv.set_defaults(fn=cmd_investigate)

    tl = sub.add_parser("tools", help="MCP tool server for one investigation run (stdio)")
    tl.add_argument("--run", required=True, help="run spec JSON written by the harness")
    tl.set_defaults(fn=cmd_tools)

    vr = sub.add_parser("verify-rules", help="recorded deploy_impact:* series vs raw queries")
    vr.add_argument("--namespace", action="append")
    vr.add_argument("--at")
    vr.add_argument("--tolerance-pct", type=float, default=1.0)
    vr.add_argument("--prometheus")
    vr.add_argument("--fixture")
    vr.add_argument("--record")
    vr.set_defaults(fn=cmd_verify_rules)

    dc = sub.add_parser("discover", help="write environment and app profiles")
    dc.add_argument("--out", help="profiles root (default artifacts.profiles_root)")
    dc.add_argument("--at")
    dc.add_argument("--annotations", action="store_true", help="read Deployment annotations from the cluster")
    dc.add_argument("--event-source", default="collector")
    dc.add_argument("--prometheus")
    dc.add_argument("--fixture")
    dc.add_argument("--record")
    dc.set_defaults(fn=cmd_discover)

    s = sub.add_parser("serve", help="run a service process")
    s.add_argument("process", choices=["api", "scheduler", "worker", "collector", "poller", "scan", "all"])
    s.set_defaults(fn=cmd_serve)

    args = p.parse_args(argv)
    fn: Callable[[argparse.Namespace], int] = args.fn
    try:
        return fn(args)
    except ConfigError as e:
        print(str(e), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
