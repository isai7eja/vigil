"""CLI: manual runs (`check`, `report`) and service processes (`serve api|scheduler|worker|collector`)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from .config import ConfigError, load_config, parse_duration


def _metrics(cfg, args):
    from .metrics import FixtureSource, PrometheusSource, RecordingSource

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


def cmd_check(args) -> int:
    from .analyzer import Analyzer, DeployTarget
    from .gitrefs import code_changes
    from .narrator import make_narrator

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
        from .k8s import load_kube, rollout_info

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


def cmd_report(args) -> int:
    from .narrator import make_narrator
    from .periodic import PeriodicReporter

    cfg = load_config(args.config)
    rep_cfg = cfg.report(args.name) if args.name else None
    namespaces = [args.namespace] if args.namespace else (rep_cfg.scope.namespaces if rep_cfg else ["*"])
    window = args.window or (rep_cfg.window if rep_cfg else "24h")
    checks = rep_cfg.checks if rep_cfg else None
    r = PeriodicReporter(cfg, _metrics(cfg, args), store=None).run(
        name=args.name or "adhoc-report",
        namespaces=namespaces,
        window_s=parse_duration(window),
        now=_parse_time(args.at),
        checks=checks,
    )
    print(json.dumps(r, indent=1, default=str))
    print("\n" + make_narrator(args.narrator or cfg.narrator, cfg.narrator_model).narrate(r))
    return 0


def cmd_serve(args) -> int:
    from . import service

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

    s = sub.add_parser("serve", help="run a service process")
    s.add_argument("process", choices=["api", "scheduler", "worker", "collector", "poller", "all"])
    s.set_defaults(fn=cmd_serve)

    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except ConfigError as e:
        print(str(e), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
