"""Phase 7.9: EventSource interface, Kfuse (recorded-shape fixture) vs collector, discovery selection."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from deploy_impact.events.source import CollectorEventSource, KfuseEventSource, select_event_source
from deploy_impact.scope import Scope
from tests.conftest import T

RESP = json.loads((Path(__file__).parent / "fixtures" / "kfuse" / "events_response.json").read_text())


def _kfuse(payload, seen=None):
    def handler(req: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(json.loads(req.content))
        return httpx.Response(200, json=payload)

    owners = {("demo", "podinfo-7d9c-abcde"): "podinfo"}
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return KfuseEventSource(
        "http://kfuse", "/api/v1/events/query", None, lambda ns, p: owners.get((ns, p)), client
    )


def test_kfuse_events_map_to_k8s_events_with_owner_resolution():
    seen: list = []
    k = _kfuse(RESP, seen)
    evs = k.events(Scope(cluster="c1", namespace="demo"), T(0), T(60), ["OOMKilling", "BackOff"])
    assert [(e.pod, e.deployment, e.reason, e.count) for e in evs] == [
        ("podinfo-7d9c-abcde", "podinfo", "OOMKilling", 2),
        ("other-5f4-zzzzz", "other", "BackOff", 5),  # pod gone: Kfuse's own deployment label
    ]
    assert seen[0]["filters"] == {"cluster": "c1", "namespace": "demo", "reason": ["OOMKilling", "BackOff"]}
    only = k.events(Scope(cluster="c1", namespace="demo", app="podinfo"), T(0), T(60), ["OOMKilling"])
    assert [e.pod for e in only] == ["podinfo-7d9c-abcde"]


def test_collector_and_kfuse_return_the_same_model(store):
    store.upsert_event(
        cluster="c1",
        uid="u1",
        namespace="demo",
        kind="Pod",
        name="podinfo-7d9c-abcde",
        deployment="podinfo",
        reason="OOMKilling",
        type="Warning",
        message="oom",
        count=2,
        first_seen=T(5),
        last_seen=T(7),
    )
    c = CollectorEventSource(store).events(
        Scope(cluster="c1", namespace="demo", app="podinfo"), T(0), T(60), ["OOMKilling"]
    )
    k = _kfuse(RESP).events(Scope(cluster="c1", namespace="demo", app="podinfo"), T(0), T(60), ["OOMKilling"])
    assert type(c[0]) is type(k[0])
    assert (c[0].pod, c[0].deployment, c[0].count) == (k[0].pod, k[0].deployment, k[0].count)


def test_discovery_prefers_kfuse_only_when_it_holds_events(cfg, store):
    src, why = select_event_source(cfg, store, T(0), kfuse=_kfuse(RESP))
    assert src.name == "kfuse" and "holds" in why
    src, _ = select_event_source(cfg, store, T(0), kfuse=_kfuse({"events": []}))
    assert src.name == "collector"
    cfg.events.source = "collector"
    src, why = select_event_source(cfg, store, T(0), kfuse=_kfuse(RESP))
    assert src.name == "collector" and why == "events.source=collector"


def test_kind_has_no_kfuse_so_collector_runs(cfg, store):
    assert cfg.events.kfuse_url == ""
    src, why = select_event_source(cfg, store, T(0))
    assert src.name == "collector" and "not configured" in why
