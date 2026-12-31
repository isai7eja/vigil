"""Intake API (FastAPI): Argo CD Notifications webhook, CI `POST /deploys`, read-only job views."""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

from deploy_impact.detector.dispatch import FlagDispatcher
from deploy_impact.detector.flags import flag_from_alert, resolution_from_alert
from deploy_impact.scheduler.engine import Engine

log = logging.getLogger(__name__)


class DeployIn(BaseModel):
    namespace: str
    deployment: str
    image: str | None = None  # new image; if omitted the cluster's current image is used
    old_image: str | None = None
    argo_app: str | None = None
    revision: str | None = None
    source: str = "ci"


class AlertmanagerIn(BaseModel):
    """Alertmanager webhook payload (version 4); only the fields we use are typed."""

    status: str | None = None
    receiver: str | None = None
    alerts: list[dict[str, Any]] = []


class ArgoResource(BaseModel):
    kind: str
    namespace: str | None = None
    name: str


class ArgoWebhookIn(BaseModel):
    """Body produced by the `deploy-impact` template in argocd-notifications-cm (dev/manifests/argocd-notifications.yaml)."""

    app: str
    trigger: str | None = None
    revision: str | None = None
    sync_finished_at: datetime | None = None
    destination_namespace: str | None = None
    resources: list[ArgoResource] = []
    images: list[str] = []


def _check_token(token: str | None) -> None:
    want = os.environ.get("INTAKE_TOKEN")
    if want and token != f"Bearer {want}":
        raise HTTPException(401, "bad token")


def make_app(engine: Engine, dispatcher: FlagDispatcher | None = None) -> FastAPI:
    """Build the intake app. Without a dispatcher, `/alerts` returns 503 (alerts would be lost silently)."""
    app = FastAPI(title="deploy-impact intake")

    @app.get("/healthz")
    def healthz() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/readyz")
    def readyz() -> dict[str, bool]:
        engine.store.count_jobs()
        return {"ok": True}

    @app.post("/deploys")
    def post_deploy(d: DeployIn, authorization: str | None = Header(default=None)) -> dict[str, str | None]:
        _check_token(authorization)
        action, job = engine.deploy_event(
            d.namespace,
            d.deployment,
            d.image,
            source=d.source,
            argo_app=d.argo_app,
            gitops_revision=d.revision,
            old_image=d.old_image,
        )
        return {"action": action, "job_id": job.id if job else None}

    @app.post("/webhooks/argocd")
    def argo_webhook(
        w: ArgoWebhookIn, authorization: str | None = Header(default=None)
    ) -> dict[str, list[dict[str, str | None]]]:
        _check_token(authorization)
        out: list[dict[str, str | None]] = []
        for r in w.resources:
            if r.kind != "Deployment":
                continue
            ns = r.namespace or w.destination_namespace
            if not ns:
                continue
            action, job = engine.deploy_event(
                ns,
                r.name,
                None,  # image read from the cluster: the webhook only says "something synced"
                source="argo_webhook",
                argo_app=w.app,
                gitops_revision=w.revision,
                sync_at=w.sync_finished_at,
            )
            out.append({"deployment": f"{ns}/{r.name}", "action": action, "job_id": job.id if job else None})
        log.info("argo webhook %s %s rev=%s → %s", w.app, w.trigger, w.revision, out)
        return {"results": out}

    @app.post("/alerts")
    def alerts(
        a: AlertmanagerIn, authorization: str | None = Header(default=None)
    ) -> dict[str, list[dict[str, str]]]:
        """Alertmanager receiver: firing DeployImpact* alerts become flags and go through the same dedupe."""
        _check_token(authorization)
        if dispatcher is None:
            raise HTTPException(503, "flag dispatcher not configured")
        out: list[dict[str, str]] = []
        now = datetime.now(UTC)
        for raw in a.alerts:
            name = str((raw.get("labels") or {}).get("alertname", "?"))
            resolved = resolution_from_alert(raw, engine.cfg.cluster)
            if resolved is not None:  # send_resolved: the investigation's timeline records the end
                scope, fp, entry = resolved
                job_id = engine.store.append_investigation_timeline(
                    scope, fp, entry | {"at": now.isoformat()}
                )
                out.append(
                    {"alert": name, "fingerprint": fp, "outcome": "resolved", "investigation": job_id or ""}
                )
                continue
            flag = flag_from_alert(raw, engine.cfg.cluster)
            if flag is None:
                out.append({"alert": name, "outcome": "ignored"})
                continue
            out.append(
                {"alert": name, "fingerprint": flag.fingerprint, "outcome": dispatcher.submit(flag, now)}
            )
        log.info("alertmanager %s → %s", a.status, out)
        return {"results": out}

    @app.get("/jobs")
    def list_jobs(limit: int = 50, type: str | None = None) -> list[dict[str, Any]]:
        return [j.as_dict() for j in engine.store.list_jobs(limit, type)]

    @app.get("/jobs/{job_id}")
    def get_job(job_id: str) -> dict[str, Any]:
        j = engine.store.get(job_id)
        if not j:
            raise HTTPException(404)
        return j.as_dict()

    @app.post("/reports/{name}/run")
    def run_report(name: str, authorization: str | None = Header(default=None)) -> dict[str, str | None]:
        _check_token(authorization)
        try:
            j = engine.enqueue_report_now(name)
        except KeyError as e:
            raise HTTPException(404, f"no periodic report named {name}") from e
        return {"job_id": j.id if j else None}

    return app
