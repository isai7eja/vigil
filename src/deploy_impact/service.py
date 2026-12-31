"""Service processes: api, scheduler, worker, collector, poller (or `all` in one process for local runs)."""

from __future__ import annotations

import logging
import os
import signal
import socket
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import FrameType

from deploy_impact.artifacts.store import FilesystemArtifactStore, RetentionDays
from deploy_impact.cluster.annotations import AppDirectory
from deploy_impact.config import Config, ConfigHolder, parse_duration
from deploy_impact.detector.dispatch import FlagDispatcher
from deploy_impact.detector.flags import Flag
from deploy_impact.events.source import select_event_source
from deploy_impact.metrics.source import PrometheusSource
from deploy_impact.scheduler.engine import Engine, K8sClusterView
from deploy_impact.slack.threads import prune as prune_slack
from deploy_impact.store.db import Store

log = logging.getLogger(__name__)
STOP = threading.Event()
SCHED_INTERVAL_S = 30
WORKER_IDLE_S = 5
POLL_INTERVAL_S = 120
DISCOVERY_EVERY_S = 3600  # event-source discovery and collector pruning (at startup, then hourly)
SCAN_SLOT_KEEP = timedelta(days=1)
FLAG_COUNTER_KEEP = timedelta(hours=2)
DISCOVERY_JOBS_LOOKBACK = 500  # recent deploy reviews scanned for each app's Argo Application
APPS = AppDirectory()  # Deployment annotations, listed once per 5 min for scans and flag dispatch
ARTIFACT_CLEANUP_EVERY = timedelta(hours=6)


def _stop(signum: int, frame: FrameType | None) -> None:
    STOP.set()


def build(config_path: str) -> tuple[ConfigHolder, Engine]:
    from deploy_impact.cluster.k8s import load_kube

    holder = ConfigHolder(config_path)
    cfg = holder.get()
    store = Store(os.environ.get("DATABASE_URL", "sqlite:///dev/.state/deploy-impact.db"))
    prom = PrometheusSource(os.environ.get("PROMETHEUS_URL") or cfg.metrics.url, cfg.metrics.timeout_s)
    load_kube()
    engine = Engine(
        holder, store, prom, K8sClusterView(), artifacts=FilesystemArtifactStore(_artifacts_root(cfg))
    )
    engine.flags = FlagDispatcher(
        lambda: engine.cfg,
        store,
        engine.artifacts,
        on_accept=_enqueue_investigation(store),
        app_allows=_investigations_allowed,
        on_dedupe=_attach_deduped(store),
    )
    engine.events, why = select_event_source(cfg, store, datetime.now(UTC))
    log.info("Kubernetes events from %s (%s)", engine.events.name, why)
    return holder, engine


def _enqueue_investigation(store: Store) -> Callable[[Flag, str | None], None]:
    """Accepted flag → queued investigation job; a worker with an agent runner picks it up."""
    from deploy_impact.harness.investigate import enqueue

    def on_accept(flag: Flag, ref: str | None) -> None:
        job = enqueue(store, flag, ref, datetime.now(UTC))
        log.info("flag %s queued as investigation %s", flag.fingerprint, job.id if job else "(duplicate)")

    return on_accept


def _attach_deduped(store: Store) -> Callable[[Flag], None]:
    """Deduped flag → timeline entry on the investigation it was deduped against."""
    from deploy_impact.harness.investigate import attach_flag

    def on_dedupe(flag: Flag) -> None:
        job_id = attach_flag(store, flag, datetime.now(UTC))
        log.info(
            "flag %s (%s) attached to investigation %s", flag.fingerprint, flag.scope, job_id or "(none)"
        )

    return on_dedupe


def _investigations_allowed(flag: Flag) -> bool:
    """deploy-impact/investigations=false (or exclude=true) on the app's Deployment turns investigations off."""
    sc = flag.scope
    if not (sc.namespace and sc.app):
        return True
    ov = APPS.overrides_of(sc.namespace, sc.app)
    return ov.investigations and not ov.exclude


def _artifacts_root(cfg: Config) -> str:
    return os.environ.get("ARTIFACTS_ROOT") or cfg.artifacts.root


def make_dispatcher(engine: Engine) -> FlagDispatcher:
    """The engine's dispatcher (set in `build`), or a new one on the engine's artifact store."""
    if isinstance(engine.flags, FlagDispatcher):
        return engine.flags
    return FlagDispatcher(
        lambda: engine.cfg,
        engine.store,
        engine.artifacts,
        on_accept=_enqueue_investigation(engine.store),
        app_allows=_investigations_allowed,
        on_dedupe=_attach_deduped(engine.store),
    )


def scan_once(engine: Engine, dispatcher: FlagDispatcher, now: datetime) -> list[str] | None:
    """Run one scan unless another replica already claimed this interval's slot. Returns summary refs."""
    from deploy_impact.detector.scan import Scanner, write_scan_summaries

    cfg = engine.cfg
    interval_s = parse_duration(cfg.scan.interval)
    slot = int(now.timestamp()) // interval_s
    slot_key = f"scan-slot:{cfg.cluster}:{slot}"
    if not engine.store.kv_claim(slot_key, {"at": now.isoformat()}):
        return None
    try:
        result = Scanner(cfg, engine.metrics, engine.store, APPS).run(now)
    except Exception:
        engine.store.kv_delete(slot_key)  # let the next tick (any replica) retry this interval
        raise
    for f in result.flags:
        outcome = dispatcher.submit(f, now)
        log.warning("scan flag %s %s → %s", f.fingerprint, f.summary, outcome)
    refs = write_scan_summaries(engine.artifacts, result, cfg.cluster, now)
    anomalous = sum(1 for a in result.apps for m in a.metrics if m.anomalous)
    log.info(
        "scan: %s apps, %s anomalous metrics, %s flags, %s summaries written",
        len(result.apps),
        anomalous,
        len(result.flags),
        len(refs),
    )
    return refs


def discover(engine: Engine, now: datetime, only_new: bool) -> list[str]:
    """Profiles: full refresh once per hour across replicas (slot), new apps after every scan."""
    from deploy_impact.discovery.profiles import ProfileStore, refresh

    cfg = engine.cfg
    if not only_new and not engine.store.kv_claim(
        f"profile-slot:{cfg.cluster}:{now:%Y%m%dT%H}", {"at": now.isoformat()}
    ):
        return []
    retention = (
        engine.metrics.runtime_retention_seconds() if isinstance(engine.metrics, PrometheusSource) else None
    )
    root = os.environ.get("PROFILES_ROOT") or cfg.artifacts.profiles_root
    argo = {
        (j.namespace, j.deployment): j.argo_app
        for j in reversed(engine.store.list_jobs(DISCOVERY_JOBS_LOOKBACK, "deploy_review"))
        if j.namespace and j.deployment and j.argo_app
    }
    return refresh(
        cfg,
        engine.metrics,
        ProfileStore(root),
        APPS,
        now,
        event_source=engine.events.name,
        retention_s=retention,
        argo_apps=argo,
        only_new=only_new,
    )


def housekeeping(engine: Engine, now: datetime) -> tuple[int, int]:
    """Expire artifacts by retention and kv state nobody updates any more (also what a deleted app leaves
    behind). Returns (artifact dirs removed, kv keys removed)."""
    retention = RetentionDays(**engine.cfg.artifacts.retention_days)
    removed = engine.artifacts.cleanup(retention, now)
    store, inv = engine.store, engine.cfg.investigations
    cooldown = timedelta(seconds=parse_duration(inv.cooldown_per_fingerprint))
    kv = (
        store.kv_delete_prefix_older("scan-slot:", now - SCAN_SLOT_KEEP)
        + store.kv_delete_prefix_older("flags-hour:", now - FLAG_COUNTER_KEEP)
        + store.kv_delete_prefix_older("flag:", now - cooldown - FLAG_COUNTER_KEEP)
        # streaks of Deployments no longer scanned (deleted apps) stop being updated
        + store.kv_delete_prefix_older("scan:", now - SCAN_SLOT_KEEP)
        + store.kv_delete_prefix_older("profile-slot:", now - SCAN_SLOT_KEEP)
        + prune_slack(engine.cfg, store, now)
        # last image seen per Deployment: refreshed by every poller pass, so only gone apps expire
        + store.kv_delete_prefix_older("seen:", now - timedelta(days=retention.reviews))
    )
    return removed, kv


def scan_loop(engine: Engine) -> None:
    """Continuous scan plus housekeeping: artifact retention and old scan slots."""
    dispatcher = make_dispatcher(engine)
    last_cleanup = datetime.min.replace(tzinfo=UTC)
    while not STOP.is_set():
        now = datetime.now(UTC)
        try:
            if engine.cfg.scan.enabled and scan_once(engine, dispatcher, now) is not None:
                discover(engine, now, only_new=True)
            discover(engine, now, only_new=False)
            if now - last_cleanup > ARTIFACT_CLEANUP_EVERY:
                removed, kv = housekeeping(engine, now)
                log.info("housekeeping: %s expired artifacts, %s stale kv keys removed", removed, kv)
                last_cleanup = now
        except Exception:
            log.exception("scan tick failed")
        STOP.wait(parse_duration(engine.cfg.scan.interval) / 5)


def check_retention(holder: ConfigHolder, prom: PrometheusSource) -> None:
    """Warn (and the analyzer caps) when Prometheus keeps less than the longest configured window."""
    from deploy_impact.config import parse_duration

    ret = prom.runtime_retention_seconds()
    cfg = holder.get()
    longest = max(
        [parse_duration(c) for c in cfg.deploy_review.checkpoints]
        + [parse_duration(r.window) * 2 for r in cfg.reports]
    )
    if ret is None:
        log.warning("could not read Prometheus retention; assuming 15d")
    elif ret < longest:
        log.warning(
            "Prometheus retention %ss < longest window %ss: long windows will be capped by available data",
            ret,
            longest,
        )
    else:
        log.info("Prometheus retention %ss covers the longest window %ss", ret, longest)


def scheduler_loop(engine: Engine) -> None:
    while not STOP.is_set():
        try:
            for j in engine.materialize_reports():
                log.info("scheduled report %s at %s", j.report_name, j.scheduled_for)
            holder = engine._cfg
            if isinstance(holder, ConfigHolder) and holder.last_error:
                log.error("config reload failed, keeping previous config: %s", holder.last_error)
        except Exception:
            log.exception("scheduler tick failed")
        STOP.wait(SCHED_INTERVAL_S)


def worker_loop(engine: Engine) -> None:
    owner = f"{socket.gethostname()}-{os.getpid()}"
    while not STOP.is_set():
        try:
            j = engine.run_one(owner)
        except Exception:
            log.exception("worker tick failed")
            j = None
        if j is None:
            STOP.wait(WORKER_IDLE_S)
        else:
            log.info("ran job %s (%s) → %s next=%s", j.id, j.type, j.state, j.next_run_at)


def poller_loop(engine: Engine) -> None:
    """Fallback for missed webhooks: every 2 min, list Argo Applications and their Deployments."""
    from kubernetes import client

    co = client.CustomObjectsApi()
    ns = os.environ.get("ARGOCD_NAMESPACE", "argocd")
    while not STOP.is_set():
        try:
            resp = co.list_namespaced_custom_object("argoproj.io", "v1alpha1", ns, "applications")
            if not isinstance(resp, dict):  # the client types custom objects as `object`; it is a JSON dict
                raise TypeError(f"unexpected Applications list response: {type(resp).__name__}")
            apps = resp["items"]
            for a in apps:
                status = a.get("status", {})
                rev = (status.get("sync") or {}).get("revision")
                dest_ns = a["spec"].get("destination", {}).get("namespace")
                for r in status.get("resources", []):
                    if r.get("kind") != "Deployment":
                        continue
                    action, job = engine.deploy_event(
                        r.get("namespace") or dest_ns,
                        r["name"],
                        None,
                        source="poller",
                        argo_app=a["metadata"]["name"],
                        gitops_revision=rev,
                    )
                    if action == "created" and job is not None:
                        log.warning(
                            "poller created job %s for %s/%s (webhook missed?)",
                            job.id,
                            r.get("namespace"),
                            r["name"],
                        )
        except Exception:
            log.exception("poller tick failed")
        STOP.wait(POLL_INTERVAL_S)


def collector_run(engine: Engine) -> None:
    """Fallback event collector: runs only while discovery finds no Kfuse events for this cluster."""
    from deploy_impact.events.collector import EventCollector

    started = False
    while not STOP.is_set():
        try:
            src, why = select_event_source(engine.cfg, engine.store, datetime.now(UTC))
            if src.name == "kfuse" and not started:
                log.info("event collector idle: %s", why)
            elif not started:
                log.info("event collector starting: %s", why)
                c = EventCollector(
                    engine.store, engine.cfg.cluster, lambda ns: engine.cfg.namespace_excluded(ns)
                )
                for target, name in ((c.run_events, "events"), (c.run_pods, "pods")):
                    threading.Thread(target=target, args=(STOP.is_set,), daemon=True, name=name).start()
                started = True
            if started:
                c.prune()
        except Exception:
            log.exception("collector tick failed")
        STOP.wait(DISCOVERY_EVERY_S)


def api_run(engine: Engine) -> None:
    import uvicorn

    from deploy_impact.intake.api import make_app

    uvicorn.run(
        make_app(engine, make_dispatcher(engine)),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
        log_level="info",
    )


def migrate(cluster: str | None = None) -> None:
    """Apply Alembic migrations (idempotent). Called by every process at start; Postgres advisory lock serializes.

    Args:
        cluster: this service's cluster name, used by migrations that backfill scope columns.
    """
    from alembic import command
    from alembic.config import Config as AlembicConfig

    here = os.path.dirname(os.path.abspath(__file__))
    cfg = AlembicConfig(os.path.join(here, "store", "migrations", "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(here, "store", "migrations"))
    cfg.set_main_option(
        "sqlalchemy.url", os.environ.get("DATABASE_URL", "sqlite:///dev/.state/deploy-impact.db")
    )
    if cluster:
        cfg.set_main_option("deploy_impact.cluster", cluster)
    command.upgrade(cfg, "head")


def run(process: str, config_path: str) -> int:
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    holder = ConfigHolder(config_path)
    migrate(holder.get().cluster)
    holder, engine = build(config_path)
    if isinstance(engine.metrics, PrometheusSource):
        check_retention(holder, engine.metrics)
    targets = {
        "scheduler": scheduler_loop,
        "worker": worker_loop,
        "poller": poller_loop,
        "scan": scan_loop,
        "collector": collector_run,
    }
    if process == "api":
        api_run(engine)
        return 0
    if process == "all":
        for name, fn in targets.items():
            threading.Thread(target=fn, args=(engine,), daemon=True, name=name).start()
        threading.Thread(target=api_run, args=(engine,), daemon=True, name="api").start()
        while not STOP.is_set():
            time.sleep(1)
        return 0
    if (
        process == "scheduler"
    ):  # poller and scan run next to the scheduler (cheap timer loops; scan slots dedupe replicas)
        threading.Thread(target=poller_loop, args=(engine,), daemon=True, name="poller").start()
        threading.Thread(target=scan_loop, args=(engine,), daemon=True, name="scan").start()
    targets[process](engine)
    return 0
