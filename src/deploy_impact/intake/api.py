"""Intake API (FastAPI): Argo CD Notifications webhook, CI `POST /deploys`, Alertmanager `POST /alerts`,
Slack `POST /slack/events`, read-only job views."""

from __future__ import annotations

import logging
import os
import time
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool

from deploy_impact.detector.dispatch import FlagDispatcher
from deploy_impact.detector.flags import flag_from_alert, resolution_from_alert
from deploy_impact.scheduler.engine import Engine
from deploy_impact.slack.signature import SlackAuthError, verify
from deploy_impact.slack.threads import SlackEnvelope, handle_event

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


async def _read_capped(request: Request, limit: int) -> bytes:
    """The raw body, refused (413) as soon as it exceeds `limit`: before hashing anything an unsigned caller
    sends, whether or not it declared a Content-Length (chunked bodies are counted while streaming)."""
    declared = request.headers.get("Content-Length")
    if declared is not None and not (declared.isascii() and declared.isdigit() and int(declared) <= limit):
        raise HTTPException(413, "body too large")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise HTTPException(413, "body too large")
    return bytes(body)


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

    @app.post("/slack/events")
    async def slack_events(request: Request) -> dict[str, Any]:
        """Slack Events API: thread replies → follow-up investigations, reactions → feedback.

        Fails closed: without a signing secret configured the endpoint answers 503; unsigned, stale or
        wrongly signed requests get 401. Slack needs an answer within 3s, so this only records and enqueues.
        """
        cfg = engine.cfg.slack
        secret = os.environ.get(cfg.signing_secret_env)
        if not secret:
            raise HTTPException(503, "Slack signing secret not configured")
        body = await _read_capped(request, cfg.max_body_bytes)
        try:
            verify(
                secret,
                request.headers.get("X-Slack-Request-Timestamp"),
                request.headers.get("X-Slack-Signature"),
                body,
                time.time(),
                cfg.max_event_age_s,
            )
        except SlackAuthError as e:
            log.warning("slack request refused: %s", e)
            raise HTTPException(401, str(e)) from None
        try:
            envelope = SlackEnvelope.model_validate_json(body)
        except ValidationError:
            raise HTTPException(400, "body is not a Slack Events API object") from None
        if envelope.type == "url_verification":
            return {"challenge": envelope.challenge}
        if envelope.type != "event_callback":
            return {"outcome": "ignored"}
        # handle_event does blocking DB work: off the event loop, so other requests are not stalled
        outcome = await run_in_threadpool(handle_event, engine.cfg, engine.store, envelope, datetime.now(UTC))
        log.info("slack %s %s → %s", envelope.event_id, (envelope.event or {}).get("type"), outcome)
        return {"outcome": outcome}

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
