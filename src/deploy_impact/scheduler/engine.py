"""Job lifecycle: intake (create/dedupe/supersede/rollback), scheduler (cron materialization), worker (run).

deploy_review:   waiting_for_rollout → observing → completed | superseded | rolled_back | insufficient_data
periodic_report: scheduled → running → completed | failed   (failed after 3 retries with backoff)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from croniter import croniter

from deploy_impact.artifacts.store import ArtifactStore, FilesystemArtifactStore, today_key
from deploy_impact.checks.periodic import PeriodicReporter
from deploy_impact.cluster.annotations import AppOverrides, parse_annotations
from deploy_impact.config import Config, ConfigHolder, fmt_duration, parse_duration
from deploy_impact.detector.flags import METRIC_FAMILY, Family, Flag, Trigger
from deploy_impact.detector.review import Analyzer, DeployTarget
from deploy_impact.events.source import CollectorEventSource, EventSource
from deploy_impact.metrics.source import MetricsSource
from deploy_impact.publish.narrator import make_narrator
from deploy_impact.publish.publishers import make_publishers, publish_all
from deploy_impact.scheduler import versions as V
from deploy_impact.scope import Scope
from deploy_impact.store.db import Job, Store, utcnow
from deploy_impact.vcs.gitrefs import code_changes, sha_from_image

log = logging.getLogger(__name__)
ROLLOUT_POLL = timedelta(seconds=30)
ROLLOUT_GIVE_UP = timedelta(hours=1)
REPORT_RETRIES = 3
MIN_DEV_DELAY = timedelta(minutes=3)  # dev time_scale floor so windows hold ≥ 6 scrapes


@dataclass
class ClusterDeployment:
    """What the cluster says about a Deployment right now."""

    image: str
    old_image: str | None
    started_at: datetime | None
    completed_at: datetime | None
    complete: bool
    annotations: dict[str, str] = field(default_factory=dict)


class ClusterView(Protocol):
    def deployment(self, namespace: str, name: str) -> ClusterDeployment | None: ...


class K8sClusterView:
    def deployment(self, namespace: str, name: str) -> ClusterDeployment | None:
        from kubernetes.client.exceptions import ApiException

        from deploy_impact.cluster.k8s import rollout_info

        try:
            ri = rollout_info(namespace, name)
        except LookupError:
            return None
        except ApiException as e:
            if e.status == 404:
                return None
            # 403 (RBAC), 5xx, outages: not "deleted". Raising lets the job retry with backoff instead of
            # giving up on a Deployment that still exists.
            log.warning("reading deployment %s/%s failed: HTTP %s", namespace, name, e.status)
            raise
        return ClusterDeployment(
            ri.new_image, ri.old_image, ri.started_at, ri.completed_at, ri.complete, ri.annotations
        )


def deploy_key(cluster: str, ns: str, dep: str, image: str) -> str:
    return f"deploy:{cluster}/{ns}/{dep}@{image}"


class FlagSink(Protocol):
    def submit(self, flag: Flag, now: datetime) -> str: ...


class Engine:
    """Intake decisions (dedupe/supersede/rollback), report materialization, and the job runner.

    Args:
        artifacts: where review/report outputs go; default: filesystem store at `artifacts.root`.
        flags: where regression flags go (the FlagDispatcher); None → no investigations are triggered.
    """

    def __init__(
        self,
        cfg: ConfigHolder | Config,
        store: Store,
        metrics: MetricsSource,
        cluster: ClusterView,
        artifacts: ArtifactStore | None = None,
        flags: FlagSink | None = None,
        events: EventSource | None = None,
    ):
        self._cfg = cfg
        self.store, self.metrics, self.cluster = store, metrics, cluster
        self.artifacts: ArtifactStore = artifacts or FilesystemArtifactStore(self.cfg.artifacts.root)
        self.flags = flags
        self.events: EventSource = events or CollectorEventSource(store)

    @property
    def cfg(self) -> Config:
        return self._cfg.get() if isinstance(self._cfg, ConfigHolder) else self._cfg

    def excluded(self, ns: str) -> bool:
        return self.cfg.namespace_excluded(ns)

    # ================= intake =================

    def deploy_event(
        self,
        namespace: str,
        deployment: str,
        new_image: str | None = None,
        *,
        source: str,
        argo_app: str | None = None,
        gitops_revision: str | None = None,
        sync_at: datetime | None = None,
        old_image: str | None = None,
        now: datetime | None = None,
    ) -> tuple[str, Job | None]:
        """Single entry point for webhook, CI and poller. Returns (action, job)."""
        cfg, now = self.cfg, now or utcnow()
        if not cfg.deploy_review.enabled:
            return "disabled", None
        if self.excluded(namespace):
            return "excluded", None
        seen_key = f"seen:{cfg.cluster}/{namespace}/{deployment}"
        seen = self.store.kv_get(seen_key) or {}
        live = self.cluster.deployment(namespace, deployment)
        overrides = parse_annotations(live.annotations if live else None, f"{namespace}/{deployment}")
        if overrides.exclude:
            return "excluded", None
        if new_image is None:
            if live is None:
                return "unknown_deployment", None
            new_image = live.image
        if not seen and live is not None and source == "poller":
            # First sighting: remember the current image, do not review what was already running.
            self.store.kv_set(seen_key, {"image": live.image, "at": now.isoformat()})
            return "baseline_recorded", None
        prev_image = seen.get("image")
        if old_image is None:
            old_image = prev_image if prev_image != new_image else (live.old_image if live else None)
        if prev_image == new_image and source == "poller":
            # refresh the key's age: only Deployments that are gone stop being seen (and expire)
            self.store.kv_set(seen_key, seen)
            return "unchanged", None

        # Rollback / supersede of active reviews for this deployment. Either way the new image gets its own
        # review (also after a rollback: it shows whether going back fixed things).
        rolled_back = False
        for j in self.store.active_jobs_for(Scope(cluster=cfg.cluster, namespace=namespace, app=deployment)):
            if j.new_image == new_image:
                continue
            if j.old_image and j.old_image == new_image:
                self.store.transition_if_active(
                    j.id, "rolled_back", f"rolled back to {new_image} at {now.isoformat()}"
                )
                log.info("job %s rolled_back (back to %s)", j.id, new_image)
                rolled_back = True
                if old_image is None or old_image == new_image:
                    old_image = j.new_image
            else:
                self.store.transition_if_active(
                    j.id, "superseded", f"superseded by {new_image} at {now.isoformat()}"
                )
                log.info("job %s superseded by %s", j.id, new_image)
                if old_image is None or old_image == new_image:
                    old_image = j.new_image

        key = deploy_key(cfg.cluster, namespace, deployment, new_image)
        existing = self.store.find_active(key)
        if existing:
            self._enrich(existing, argo_app, gitops_revision, sync_at)
            return "duplicate", existing
        job = self.store.insert_job(
            type="deploy_review",
            dedupe_key=key,
            spec=self._deploy_spec(namespace, deployment, overrides),
            scope={"namespace": namespace, "deployment": deployment},
            state="waiting_for_rollout",
            next_run_at=now,
            source=source,
            cluster=cfg.cluster,
            namespace=namespace,
            deployment=deployment,
            app=deployment,
            argo_app=argo_app,
            old_image=old_image,
            new_image=new_image,
            gitops_revision=gitops_revision,
            old_source_sha=sha_from_image(cfg, old_image),
            new_source_sha=sha_from_image(cfg, new_image),
            sync_at=sync_at or now,
        )
        if job is None:  # lost a race with another intake path
            existing = self.store.find_active(key)
            return "duplicate", existing
        self.store.kv_set(seen_key, {"image": new_image, "at": now.isoformat()})
        self._maybe_batch(job, now)
        log.info(
            "created deploy_review %s for %s/%s %s → %s (%s)",
            job.id,
            namespace,
            deployment,
            old_image,
            new_image,
            source,
        )
        return ("created_after_rollback" if rolled_back else "created"), job

    def _enrich(self, job: Job, argo_app: str | None, rev: str | None, sync_at: datetime | None) -> None:
        changes: dict[str, Any] = {}
        if argo_app and not job.argo_app:
            changes["argo_app"] = argo_app
        if rev and not job.gitops_revision:
            changes["gitops_revision"] = rev
        if sync_at and job.source == "ci":
            changes["sync_at"] = sync_at
        if changes:
            self.store.save(job, release=False, **changes)

    def _deploy_spec(self, ns: str, dep: str, ov: AppOverrides) -> dict[str, Any]:
        """Spec snapshot: config, then tasks.yaml overrides, then Deployment annotations."""
        cfg = self.cfg
        cps, min_req = cfg.deploy_review.for_target(ns, dep)
        if ov.checkpoints:
            cps = [parse_duration(c) for c in ov.checkpoints]
        if ov.min_requests is not None:
            min_req = ov.min_requests
        return {
            "checkpoints_s": cps,
            "min_requests": min_req,
            "slack_channel": ov.slack_channel or cfg.defaults.slack_channel,
            "owners": ov.owners,
            "repo": ov.repo,
            "investigations": ov.investigations,
            "annotation_errors": ov.errors,
            "checks": cfg.deploy_review.checks,
            "compare": cfg.deploy_review.compare,
            "final_checkpoint_extras": cfg.deploy_review.final_checkpoint_extras,
            "publish": cfg.deploy_review.publish,
            "time_scale": cfg.dev.time_scale,
        }

    # ================= scheduler =================

    def materialize_reports(self, now: datetime | None = None) -> list[Job]:
        """Create a periodic_report job when a cron fire time is due. Restart-safe: the last fire time is stored,
        the dedupe key includes the fire time, and after downtime only the most recent missed fire runs."""
        cfg, now = self.cfg, now or utcnow()
        created = []
        for r in cfg.reports:
            st_key = f"schedule:{cfg.cluster}/{r.name}"
            st = self.store.kv_get(st_key)
            if not st or st.get("schedule") != r.schedule:
                self.store.kv_set(st_key, {"last_fire": now.isoformat(), "schedule": r.schedule})
                continue
            it = croniter(r.schedule, datetime.fromisoformat(st["last_fire"]))
            due = None
            nxt = it.get_next(datetime)
            while nxt <= now:
                due, nxt = nxt, it.get_next(datetime)
            if due is None:
                continue
            j = self.store.insert_job(
                type="periodic_report",
                dedupe_key=f"report:{cfg.cluster}/{r.name}@{due.isoformat()}",
                spec=r.model_dump(),
                scope=r.scope.model_dump(),
                state="scheduled",
                next_run_at=due,
                source="scheduler",
                report_name=r.name,
                scheduled_for=due,
                cluster=cfg.cluster,
            )
            self.store.kv_set(st_key, {"last_fire": due.isoformat(), "schedule": r.schedule})
            if j:
                created.append(j)
        return created

    def enqueue_report_now(self, name: str, now: datetime | None = None) -> Job | None:
        cfg, now = self.cfg, now or utcnow()
        r = cfg.report(name)
        return self.store.insert_job(
            type="periodic_report",
            dedupe_key=f"report:{cfg.cluster}/{r.name}@manual-{now.isoformat()}",
            spec=r.model_dump(),
            scope=r.scope.model_dump(),
            state="scheduled",
            next_run_at=now,
            source="manual",
            report_name=r.name,
            scheduled_for=now,
            cluster=cfg.cluster,
        )

    # ================= worker =================

    def run_one(self, owner: str, now: datetime | None = None) -> Job | None:
        job = self.store.claim_due(owner, now)
        if job is None:
            return None
        try:
            if job.type == "deploy_review":
                return self._run_deploy(job, now or utcnow())
            if job.type == "batch_review":
                return self._run_batch(job, now or utcnow())
            return self._run_report(job, now or utcnow())
        except Exception as e:
            log.exception("job %s failed", job.id)
            return self._fail(job, e, now or utcnow())

    def _fail(self, job: Job, e: Exception, now: datetime) -> Job:
        attempts = job.attempts + 1
        if job.type == "periodic_report":
            if attempts > REPORT_RETRIES:
                return self.store.save(
                    job,
                    state="failed",
                    attempts=attempts,
                    error=str(e)[:2000],
                    finished_at=now,
                    next_run_at=None,
                )
            return self.store.save(
                job,
                state="scheduled",
                attempts=attempts,
                error=str(e)[:2000],
                next_run_at=now + timedelta(seconds=60 * 2**attempts),
            )
        # deploy review: transient error (e.g. Prometheus down) → retry the same step with backoff, max 1h
        return self.store.save(
            job,
            attempts=attempts,
            error=str(e)[:2000],
            next_run_at=now + timedelta(seconds=min(3600, 30 * 2**attempts)),
        )

    def _delay(self, job: Job, nominal_s: int) -> timedelta:
        scale = (job.spec or {}).get("time_scale", 1.0) or 1.0
        d = timedelta(seconds=nominal_s / scale)
        return max(d, MIN_DEV_DELAY) if scale > 1 else d

    def _run_deploy(self, job: Job, now: datetime) -> Job:
        if job.namespace is None or job.deployment is None or job.new_image is None:
            raise ValueError(f"deploy_review job {job.id} lacks namespace/deployment/new_image")
        live = self.cluster.deployment(job.namespace, job.deployment)
        if job.state == "waiting_for_rollout":
            if live is None:  # not created yet, or deleted (app offboarded): give up like a stuck rollout
                if now - (job.sync_at or job.created_at) > ROLLOUT_GIVE_UP:
                    log.info(
                        "job %s %s/%s gave up: deployment not found", job.id, job.namespace, job.deployment
                    )
                    return self.store.save(
                        job,
                        state="insufficient_data",
                        verdict="insufficient_data",
                        finished_at=now,
                        next_run_at=None,
                        error="deployment not found (deleted?)",
                    )
                return self.store.save(job, next_run_at=now + ROLLOUT_POLL)
            if live.image != job.new_image:
                if now - (job.sync_at or job.created_at) > ROLLOUT_GIVE_UP:
                    log.info(
                        "job %s %s/%s gave up: new image never rolled out",
                        job.id,
                        job.namespace,
                        job.deployment,
                    )
                    return self.store.save(
                        job,
                        state="insufficient_data",
                        verdict="insufficient_data",
                        finished_at=now,
                        next_run_at=None,
                        error=f"new image never rolled out (cluster runs {live.image})",
                    )
                return self.store.save(job, next_run_at=now + ROLLOUT_POLL)
            if not live.complete or live.completed_at is None:
                return self.store.save(
                    job, next_run_at=now + ROLLOUT_POLL, rollout_started_at=live.started_at
                )
            first = job.spec["checkpoints_s"][0]
            log.info("job %s rollout complete at %s", job.id, live.completed_at.isoformat())
            return self.store.save(
                job,
                state="observing",
                rollout_started_at=live.started_at or job.sync_at,
                rollout_completed_at=live.completed_at,
                checkpoint_index=0,
                next_run_at=live.completed_at + self._delay(job, first),
            )

        # observing
        if live is not None and live.image != job.new_image:
            # Intake normally catches this first; the worker double-checks before analyzing.
            state = "rolled_back" if live.image == job.old_image else "superseded"
            return self.store.save(
                job, state=state, finished_at=now, next_run_at=None, error=f"cluster now runs {live.image}"
            )
        if job.rollout_started_at is None or job.rollout_completed_at is None:
            raise ValueError(f"deploy_review job {job.id} is observing without rollout timestamps")
        completed_at = job.rollout_completed_at  # `job` is rebound by save() below
        cps = job.spec["checkpoints_s"]
        i = job.checkpoint_index
        nominal = cps[i]
        final = i == len(cps) - 1
        early = i == 0 and len(cps) > 1 and nominal <= 900
        elapsed = now - job.rollout_completed_at
        # In dev (time_scale) the analysis window is the real elapsed time; in prod it equals the checkpoint.
        window_s = min(nominal, int(elapsed.total_seconds()))
        target = DeployTarget(
            job.namespace,
            job.deployment,
            job.old_image,
            job.new_image,
            job.rollout_started_at,
            job.rollout_completed_at,
            min_requests=job.spec.get("min_requests"),
        )
        cfg = self.cfg
        analysis = Analyzer(cfg, self.metrics).analyze_deploy(
            target,
            window_s,
            now,
            final=final and "right_sizing" in job.spec.get("final_checkpoint_extras", []),
            early=early,
        )
        d = analysis.to_dict()
        d["checkpoint"] = fmt_duration(nominal)
        d["job_id"] = job.id
        d["oom_events"] = [
            e.as_row()
            for e in self.events.events(
                Scope(cluster=self.cfg.cluster, namespace=job.namespace, app=job.deployment),
                job.rollout_completed_at,
                now,
                ["OOMKilled", "OOMKilling", "Evicted", "BackOff"],
            )
        ]
        if any(e["reason"] in ("OOMKilled", "OOMKilling") for e in d["oom_events"]):
            for c in d["checks"]:
                if c["name"] == "restarts_oom" and c["status"] != "regression":
                    c["status"] = "regression"
                    c["note"] = "OOMKilled events recorded by the event collector"
            if d["verdict"] in ("no_significant_change", "improvement"):
                d["verdict"] = "regression"
                d["publish"] = True
        self._compare_last_stable(job, d, window_s, now)
        try:
            d["code_changes"] = code_changes(cfg, job.old_image, job.new_image, repo=job.spec.get("repo"))
        except Exception as e:  # never fail the job on code refs
            d["code_changes"] = {"note": f"code references unavailable: {e}"}
        text = make_narrator(cfg.narrator, cfg.narrator_model).narrate(d)
        result = {
            "checkpoint": d["checkpoint"],
            "evaluated_at": now.isoformat(),
            "analysis": d,
            "text": text,
            "published": {},
        }
        result["artifacts"] = self._write_review(job, d, text)
        results = [r for r in (job.results or []) if r.get("checkpoint") != d["checkpoint"]] + [result]
        job = self.store.save(job, release=False, results=results)  # store before publishing (at-least-once)
        if d["verdict"] == "insufficient_data" and not final:
            d["publish"] = False  # re-checked at the next checkpoint; only the final one reports it
        if d["publish"]:
            title = f"deploy-review {job.namespace}-{job.deployment} {d['checkpoint']} {d['verdict']}"
            result["published"] = publish_all(
                make_publishers(cfg, job.spec.get("publish", ["stdout"])), title, text, d
            )
            results[-1] = result
            self._flag_regression(job, d, now, "deploy_regression")
        if final:
            state = "insufficient_data" if d["verdict"] == "insufficient_data" else "completed"
            return self.store.save(
                job, results=results, state=state, verdict=d["verdict"], finished_at=now, next_run_at=None
            )
        nxt = completed_at + self._delay(job, cps[i + 1])
        verdict = d["verdict"] if d["verdict"] != "insufficient_data" else job.verdict
        return self.store.save(
            job,
            results=results,
            checkpoint_index=i + 1,
            next_run_at=max(nxt, now + timedelta(seconds=5)),
            verdict=verdict,
        )

    def _run_report(self, job: Job, now: datetime) -> Job:
        cfg = self.cfg
        job = self.store.save(job, release=False, state="running")
        spec = job.spec
        window_s = parse_duration(spec["window"])
        rep = PeriodicReporter(cfg, self.metrics, self.store, self.events, self.artifacts).run(
            name=spec["name"],
            namespaces=spec.get("scope", {}).get("namespaces", ["*"]),
            window_s=window_s,
            now=now,
            checks=spec["checks"],
            focus=spec.get("focus"),
        )
        rep["job_id"] = job.id
        text = make_narrator(cfg.narrator, cfg.narrator_model).narrate(rep, spec.get("focus"))
        scope, day = Scope(cluster=cfg.cluster), today_key(now)
        refs = [
            self.artifacts.write_json(scope, "reports", day, f"{spec['name']}-{now:%H%M%S}.json", rep),
            self.artifacts.write_text(scope, "reports", day, f"{spec['name']}-{now:%H%M%S}.md", text),
        ]
        published = publish_all(
            make_publishers(cfg, spec.get("publish", ["file"])), f"report {spec['name']}", text, rep
        )
        return self.store.save(
            job,
            state="completed",
            results=[
                {
                    "generated_at": now.isoformat(),
                    "analysis": rep,
                    "text": text,
                    "published": published,
                    "artifacts": refs,
                }
            ],
            finished_at=now,
            next_run_at=None,
        )

    # ================= outputs =================

    def _review_scope(self, job: Job) -> Scope:
        return Scope(cluster=self.cfg.cluster, namespace=job.namespace, app=job.app or job.deployment)

    def _write_review(self, job: Job, d: dict[str, Any], text: str) -> list[str]:
        """reviews/{job_id}/analysis-{checkpoint}.json + verdict-{checkpoint}.md."""
        scope, cp = self._review_scope(job), d["checkpoint"]
        return [
            self.artifacts.write_json(scope, "reviews", job.id, f"analysis-{cp}.json", d),
            self.artifacts.write_text(scope, "reviews", job.id, f"verdict-{cp}.md", text),
        ]

    def _flag_regression(self, job: Job, d: dict[str, Any], now: datetime, trigger: Trigger) -> None:
        """A published regression becomes one flag per problem family (dispatcher dedupes with alerts/scans)."""
        if self.flags is None or d["verdict"] != "regression":
            return
        if not job.spec.get("investigations", True):
            log.info("job %s: investigations disabled by annotation", job.id)
            return
        families: dict[Family, dict[str, Any]] = {}
        compared: dict[Family, str] = {}
        ls = d.get("vs_last_stable") or {}
        ls_checks = ls.get("checks", []) if ls.get("comparable") else []
        for against, checks in (("previous_version", d["checks"]), ("last_stable", ls_checks)):
            for c in checks:
                fam = METRIC_FAMILY.get(c["name"])
                if c["status"] == "regression" and fam and fam not in families:
                    families[fam], compared[fam] = c, against
        for fam, c in families.items():
            flag = Flag(
                trigger=trigger,
                family=fam,
                scope=self._review_scope(job),
                metric=c["name"],
                observed_at=now,
                summary=f"{job.namespace}/{job.deployment} {job.new_image}: {c['name']} regression at {d['checkpoint']}",
                facts={
                    "check": c,
                    "compared_with": compared[fam],
                    "last_stable_image": ls.get("image"),
                    "old_image": job.old_image,
                    "new_image": job.new_image,
                    "checkpoint": d["checkpoint"],
                },
                parent_job_id=job.id,
            )
            try:
                outcome = self.flags.submit(flag, now)
            except Exception:  # the review is already saved and published; flagging must not fail the job
                log.exception("job %s: submitting flag %s failed", job.id, flag.fingerprint)
                continue
            log.info("deploy review %s flag %s → %s", job.id, flag.fingerprint, outcome)

    # ================= last stable version + deploy trains =================

    def _min_stable_runtime(self, job: Job) -> timedelta:
        return self._delay(job, parse_duration(self.cfg.deploy_review.last_stable_min_runtime))

    def _versions(self, job: Job) -> list[V.Version]:
        return V.timeline(self.store.deploy_jobs(self._review_scope(job)))

    def _compare_last_stable(self, job: Job, d: dict[str, Any], window_s: int, now: datetime) -> None:
        """New version vs the last stable version, when that is not simply the previous version."""
        if (
            job.rollout_completed_at is None
            or job.new_image is None
            or job.namespace is None
            or job.deployment is None
        ):
            return
        vs = self._versions(job)
        idx = next((i for i, v in enumerate(vs) if v.job_id == job.id), len(vs))
        ls = V.last_stable(vs, idx, self._min_stable_runtime(job), now)
        if ls is None or ls.until is None or ls.image == job.old_image:
            return
        target = DeployTarget(
            job.namespace,
            job.deployment,
            ls.image,
            job.new_image,
            ls.until,
            job.rollout_completed_at,
            min_requests=job.spec.get("min_requests"),
        )
        a = Analyzer(self.cfg, self.metrics).analyze_deploy(target, window_s, now).to_dict()
        # Comparable only if the last stable version's pods were at least as old as the new version's are now;
        # otherwise young-pod memory makes the new version look worse.
        rt = ls.runtime(now)
        comparable = rt is None or rt >= now - job.rollout_completed_at
        d["vs_last_stable"] = {
            "image": ls.image,
            "until": ls.until.isoformat(),
            "verdict": a["verdict"],
            "comparable": comparable,
            "checks": a["checks"],
        }
        if (
            comparable
            and a["verdict"] == "regression"
            and d["verdict"] in ("no_significant_change", "improvement")
        ):
            d["verdict"], d["publish"] = "regression", True
            d.setdefault("notes", []).append(
                f"Not worse than the previous version, but worse than the last stable version {ls.image}:"
                " the change accumulated over several deploys."
            )

    def _maybe_batch(self, head: Job, now: datetime) -> Job | None:
        """≥ batch_after_superseded versions in a row superseded early → one batch review of the train."""
        cfg = self.cfg
        if head.namespace is None or head.deployment is None or head.new_image is None:
            return None
        vs = self._versions(head)
        train = V.trailing_train(vs)
        if len(train) < cfg.deploy_review.batch_after_superseded:
            return None
        first = vs.index(train[0])
        ls = V.last_stable(vs, first, self._min_stable_runtime(head), now)
        if ls is None or ls.until is None:
            log.info("deploy train on %s/%s but no last stable version yet", head.namespace, head.deployment)
            return None
        scope = self._review_scope(head)
        key = f"batch:{cfg.cluster}/{head.namespace}/{head.deployment}@{ls.image}"
        members = [v.image for v in train] + [head.new_image]
        due = now + self._delay(head, head.spec["checkpoints_s"][0])
        for b in self.store.active_batches_for(scope):
            if b.dedupe_key != key:
                self.store.transition_if_active(b.id, "superseded", f"new train after last stable {ls.image}")
        existing = self.store.find_active(key)
        if existing:
            log.info(
                "batch %s: train grows to %s versions (head %s)", existing.id, len(members), head.new_image
            )
            if existing.lease_owner is not None:  # a worker is evaluating it right now; leave that run alone
                log.info("batch %s is being evaluated; %s will be a new train", existing.id, head.new_image)
                return existing
            return self.store.save(
                existing,
                release=False,
                batch_versions=members,
                new_image=head.new_image,
                next_run_at=due,
                spec=existing.spec | {"head_since": now.isoformat()},
            )
        job = self.store.insert_job(
            type="batch_review",
            dedupe_key=key,
            spec=head.spec | {"head_since": now.isoformat()},
            scope=head.scope,
            state="observing",
            next_run_at=due,
            source="engine",
            cluster=cfg.cluster,
            namespace=head.namespace,
            deployment=head.deployment,
            app=head.app or head.deployment,
            argo_app=head.argo_app,
            old_image=ls.image,
            new_image=head.new_image,
            old_source_sha=sha_from_image(cfg, ls.image),
            rollout_started_at=ls.until,  # baseline window ends where the last stable version was replaced
            batch_versions=members,
        )
        if job:
            log.info("created batch_review %s: %s vs last stable %s", job.id, members, ls.image)
        return job

    def _run_batch(self, job: Job, now: datetime) -> Job:
        """Review the train's newest version against the last stable version, with one combined git compare."""
        cfg = self.cfg
        if job.namespace is None or job.deployment is None or job.new_image is None or job.old_image is None:
            raise ValueError(f"batch_review job {job.id} lacks target fields")
        if job.rollout_started_at is None:
            raise ValueError(f"batch_review job {job.id} has no baseline anchor")
        live = self.cluster.deployment(job.namespace, job.deployment)
        if live is not None and live.image == job.old_image:
            return self.store.save(
                job,
                state="superseded",
                finished_at=now,
                next_run_at=None,
                error="train rolled back to last stable",
            )
        head = self.store.latest_deploy_job(self._review_scope(job))
        if (
            live is None
            or live.image != job.new_image
            or head is None
            or head.new_image != job.new_image
            or head.rollout_completed_at is None
        ):
            head_since = datetime.fromisoformat(job.spec.get("head_since") or job.created_at.isoformat())
            if now - head_since > ROLLOUT_GIVE_UP:
                return self.store.save(
                    job,
                    state="superseded",
                    finished_at=now,
                    next_run_at=None,
                    error="train head never settled",
                )
            return self.store.save(job, next_run_at=now + ROLLOUT_POLL)
        nominal = job.spec["checkpoints_s"][0]
        due = head.rollout_completed_at + self._delay(job, nominal)
        if now < due:
            return self.store.save(job, next_run_at=due)
        window_s = min(nominal, int((now - head.rollout_completed_at).total_seconds()))
        target = DeployTarget(
            job.namespace,
            job.deployment,
            job.old_image,
            job.new_image,
            job.rollout_started_at,
            head.rollout_completed_at,
            min_requests=job.spec.get("min_requests"),
        )
        d = Analyzer(cfg, self.metrics).analyze_deploy(target, window_s, now).to_dict()
        d.update(
            kind="batch_review",
            checkpoint=fmt_duration(nominal),
            job_id=job.id,
            batch_versions=job.batch_versions or [],
        )
        try:
            # one compare over the whole train
            d["code_changes"] = code_changes(cfg, job.old_image, job.new_image, repo=job.spec.get("repo"))
        except Exception as e:  # never fail the job on code refs
            d["code_changes"] = {"note": f"code references unavailable: {e}"}
        text = make_narrator(cfg.narrator, cfg.narrator_model).narrate(d)
        result: dict[str, Any] = {
            "checkpoint": d["checkpoint"],
            "evaluated_at": now.isoformat(),
            "analysis": d,
            "text": text,
            "published": {},
        }
        result["artifacts"] = self._write_review(job, d, text)
        job = self.store.save(job, release=False, results=[result])
        if d["publish"] or d["verdict"] == "regression":
            title = f"batch-review {job.namespace}-{job.deployment} {len(d['batch_versions'])} versions {d['verdict']}"
            result["published"] = publish_all(
                make_publishers(cfg, job.spec.get("publish", ["stdout"])), title, text, d
            )
            self._flag_regression(job, d, now, "batch_regression")
        return self.store.save(
            job, results=[result], state="completed", verdict=d["verdict"], finished_at=now, next_run_at=None
        )
