"""Every domain query is scoped (cluster always), and the 0002 migration backfills scope columns."""

from __future__ import annotations

import inspect
import os

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config as AlembicConfig
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, event, text

from deploy_impact.scope import Scope
from deploy_impact.store.db import Base, Store
from tests.conftest import T

# Operational methods: by primary key, the worker queue, health, KV, maintenance. Everything else is domain.
OPERATIONAL = {
    "get", "insert_job", "find_active", "list_jobs", "claim_due", "save", "transition_if_active", "count_jobs",
    "kv_get", "kv_set", "kv_update", "kv_delete", "kv_claim", "kv_delete_prefix_older", "upsert_event", "prune_events",
    "claim_investigation", "merge_spec",  # by job id, like save
}  # fmt: skip


def test_every_domain_store_method_takes_a_scope():
    public = {n: f for n, f in inspect.getmembers(Store, inspect.isfunction) if not n.startswith("_")}
    domain = set(public) - OPERATIONAL
    assert domain, "no domain methods found"
    for name in domain:
        params = inspect.signature(public[name]).parameters
        assert "scope" in params, f"Store.{name} has no scope parameter"


def test_domain_queries_filter_by_cluster(store):
    sql: list[str] = []
    event.listen(store.engine, "before_cursor_execute", lambda c, cur, stmt, *a: sql.append(stmt))
    app = Scope(cluster="c1", namespace="demo", app="podinfo")
    ns = Scope(cluster="c1", namespace="demo")
    store.active_jobs_for(app)
    store.latest_deploy_job(app)
    store.current_version_since(app)
    store.events_between(app, T(0), T(60), ["OOMKilled"])
    store.events_between(ns, T(0), T(60), ["OOMKilled"])
    store.deploy_verdicts_between(Scope(cluster="c1"), T(0), T(60))
    selects = [s for s in sql if s.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 6
    for s in selects:
        assert "cluster = " in s, s


def test_app_scoped_methods_reject_app_less_scope(store):
    with pytest.raises(ValueError):
        store.active_jobs_for(Scope(cluster="c1", namespace="demo"))


def test_scope_isolates_clusters(store):
    for c in ("c1", "c2"):
        store.insert_job(
            type="deploy_review",
            dedupe_key=f"{c}/demo/podinfo/img",
            spec={},
            scope={},
            state="observing",
            cluster=c,
            namespace="demo",
            deployment="podinfo",
            app="podinfo",
        )
    jobs = store.active_jobs_for(Scope(cluster="c1", namespace="demo", app="podinfo"))
    assert [j.cluster for j in jobs] == ["c1"]


def _alembic(url: str, cluster: str | None = None) -> AlembicConfig:
    here = os.path.join(os.path.dirname(__file__), "..", "src", "deploy_impact", "store", "migrations")
    cfg = AlembicConfig(os.path.join(here, "alembic.ini"))
    cfg.set_main_option("script_location", here)
    cfg.set_main_option("sqlalchemy.url", url)
    if cluster:
        cfg.set_main_option("deploy_impact.cluster", cluster)
    return cfg


def test_migration_0002_backfills_and_matches_models(tmp_path):
    url = f"sqlite:///{tmp_path / 'm.db'}"
    command.upgrade(_alembic(url), "0001")
    eng = create_engine(url)
    with eng.begin() as c:
        c.execute(
            text(
                "INSERT INTO jobs (id, type, dedupe_key, spec, scope, results, state, attempts, created_at, updated_at,"
                " checkpoint_index, namespace, deployment) VALUES ('j1', 'deploy_review', 'k', '{}', '{}', '[]',"
                " 'completed', 0, '2026-12-31', '2026-12-31', 0, 'demo', 'podinfo')"
            )
        )
        c.execute(
            text(
                "INSERT INTO events (uid, namespace, kind, name, reason, type, message, count, first_seen,"
                " last_seen) VALUES ('e1', 'demo', 'Pod', 'p', 'OOMKilled', 'Warning', '', 1, '2026-12-31',"
                " '2026-12-31')"
            )
        )
    command.upgrade(_alembic(url, cluster="kind-x"), "head")
    with eng.connect() as c:
        assert c.execute(text("SELECT cluster, app FROM jobs")).one() == ("kind-x", "podinfo")
        assert c.execute(text("SELECT cluster FROM events")).scalar_one() == "kind-x"
        diff = compare_metadata(MigrationContext.configure(c), Base.metadata)
    assert diff == [], diff


def test_every_promql_selector_is_namespace_scoped():
    """Scan the query layer: every metric selector produced by a builder carries the scope's namespace."""
    import re

    from deploy_impact.metrics import queries as Q

    args = {
        "ns": "scopens",
        "namespace": "scopens",
        "ns_sel": 'namespace="scopens"',
        "pods": "^(p1)$",
        "deployment": "podinfo",
        "image": "demo/podinfo:v1",
        "service": "podinfo",
        "window_s": 3600,
        "interval_s": 300,
        "step": "1m",
        "rate_w": "5m",
        "quantile": 0.95,
        "resource": "cpu",
        "kind": "requests",
        "min_requests": 100,
        "series": "deploy_impact:deployment_cpu:sum",
        "template": 'sum(rate(http_requests_total{namespace="{ns}", pod=~"{pods}"}[{rw}]))',
    }
    checked = 0
    for name, fn in inspect.getmembers(Q, inspect.isfunction):
        params = inspect.signature(fn).parameters
        if fn.__module__ != Q.__name__ or not {"ns", "ns_sel", "namespace"} & set(params):
            continue
        if name.startswith("_") or name == "by_deployment":  # helpers; covered through their callers
            continue
        for series in (Q.series_for(True, "5m"), Q.series_for(False, "5m")):
            promql = fn(
                **{p: args[p] for p in params if p in args} | ({"s": series} if "s" in params else {})
            )
            if isinstance(promql, dict):  # rule_equivalence: {name: (raw, recorded)}
                promql = " ".join(x for pair in promql.values() for x in pair)
            selectors = re.findall(r"\{[^{}]*\}", promql)
            assert selectors, name
            for sel in selectors:
                assert "scopens" in sel, f"{name}: unscoped selector {sel}"
        checked += 1
    assert checked >= 25
