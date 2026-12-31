from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from deploy_impact.config import load_config
from deploy_impact.metrics.source import Sample
from deploy_impact.scheduler.engine import ClusterDeployment
from deploy_impact.store.db import Store

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
os.environ.setdefault("DEPLOY_IMPACT_NO_REGISTRY", "1")


@pytest.fixture
def cfg(tmp_path):
    c = load_config(ROOT / "config" / "tasks.yaml")
    c.publishers["file"].model_extra["dir"] = str(tmp_path / "reports")
    c.deploy_review.publish = ["file"]
    c.git.provider = "none"
    c.artifacts.root = str(tmp_path / "artifacts")
    c.deploy_review.overrides.pop("demo/podinfo", None)  # unit tests use the production min_requests
    return c


@pytest.fixture
def store(tmp_path):
    return Store(f"sqlite:///{tmp_path / 'jobs.db'}", create=True)


@dataclass
class FakeCluster:
    """What `kubectl get deploy` would say. Tests mutate it to simulate rollouts."""

    deps: dict

    def deployment(self, ns, name):
        return self.deps.get(f"{ns}/{name}")

    def set(self, key, image, old=None, started=None, completed=None, complete=True):
        self.deps[key] = ClusterDeployment(image, old, started, completed, complete)


@pytest.fixture
def cluster():
    return FakeCluster({})


class FakeMetrics:
    """Answers PromQL by substring rules; `image_values` switches numbers by the pod set being queried."""

    def __init__(self, per_version: dict[str, dict[str, float]], pods: dict[str, list[str]]):
        self.per_version, self.pods = per_version, pods
        self.calls: list[str] = []

    def query(self, promql, at):
        self.calls.append(promql)
        if promql.startswith("max by (pod) (max_over_time("):
            for img, pods in self.pods.items():
                if img.split(":")[-1].replace(".", "\\\\.").replace("-", "\\\\-") in promql or (
                    img == "*" and "kube_pod_container_info" not in promql
                ):
                    return [Sample({"pod": p}, 1.0) for p in pods]
            return []
        version = None
        for img, pods in self.pods.items():
            if pods and pods[0].replace("-", "\\\\-") in promql:
                version = img
        vals = self.per_version.get(version or "", {}) if version else {"spec_replicas": 2.0}
        for key, v in vals.items():
            if key in promql:
                return [] if v is None else [Sample({}, v)]
        return []


def T(minutes: float) -> datetime:
    return datetime(2026, 12, 31, 12, 0, tzinfo=UTC) + timedelta(minutes=minutes)
