"""MetricsSource interface (D4): Prometheus HTTP API now, Kfuse PromQL endpoint later with identical queries.

Only instant queries are used; window statistics are expressed in PromQL (rate over [L], subqueries), so a
whole window is one HTTP call and results are deterministic for a given evaluation time.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx


@dataclass(frozen=True)
class Sample:
    labels: dict[str, str]
    value: float


class MetricsError(Exception):
    pass


class MetricsSource(Protocol):
    def query(self, promql: str, at: datetime) -> list[Sample]: ...


def _key(promql: str, at: datetime) -> str:
    norm = " ".join(promql.split())
    return hashlib.sha256(f"{norm}@{int(at.timestamp())}".encode()).hexdigest()[:24]


def _parse(payload: dict[str, Any]) -> list[Sample]:
    if payload.get("status") != "success":
        raise MetricsError(f"{payload.get('errorType')}: {payload.get('error')}")
    data = payload["data"]
    if data["resultType"] == "scalar":
        return [Sample({}, float(data["result"][1]))]
    out = []
    for r in data["result"]:
        v = float(r["value"][1])
        if math.isnan(v) or math.isinf(v):
            continue
        out.append(Sample(dict(r["metric"]), v))
    return out


class PrometheusSource:
    def __init__(self, url: str, timeout_s: float = 30.0, client: httpx.Client | None = None):
        self.url = url.rstrip("/")
        # trust_env=False: never route cluster-internal metrics traffic through a host proxy.
        self.client = client or httpx.Client(timeout=timeout_s, trust_env=False)

    def query(self, promql: str, at: datetime) -> list[Sample]:
        try:
            r = self.client.post(
                f"{self.url}/api/v1/query", data={"query": promql, "time": f"{at.timestamp():.3f}"}
            )
        except httpx.HTTPError as e:
            raise MetricsError(f"prometheus unreachable: {e}") from e
        if r.status_code >= 500:
            raise MetricsError(f"prometheus HTTP {r.status_code}: {r.text[:200]}")
        try:
            return _parse(r.json())
        except (ValueError, KeyError) as e:
            raise MetricsError(f"bad prometheus response: {e}; query={promql[:200]}") from e

    def runtime_retention_seconds(self) -> int | None:
        """D5: read Prometheus' configured TSDB retention (None if unknown)."""
        from deploy_impact.config import parse_duration

        try:
            r = self.client.get(f"{self.url}/api/v1/status/flags")
            ret = r.json()["data"].get("storage.tsdb.retention.time")
            return parse_duration(ret) if ret and ret != "0s" else None
        except Exception:
            return None


class RecordingSource:
    """Wraps a live source and stores every response, to build test fixtures from a real cluster."""

    def __init__(self, inner: MetricsSource, path: Path):
        self.inner, self.path = inner, path
        self.data: dict[str, dict[str, Any]] = json.loads(path.read_text()) if path.exists() else {}

    def query(self, promql: str, at: datetime) -> list[Sample]:
        res = self.inner.query(promql, at)
        self.data[_key(promql, at)] = {
            "query": " ".join(promql.split()),
            "at": at.astimezone(UTC).isoformat(),
            "result": [{"labels": s.labels, "value": s.value} for s in res],
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=1, sort_keys=True))
        return res


class FixtureSource:
    """Replays recorded responses. Unknown queries raise, so tests notice query changes."""

    def __init__(self, path: Path | dict[str, Any]):
        self.data: dict[str, Any] = path if isinstance(path, dict) else json.loads(Path(path).read_text())

    def query(self, promql: str, at: datetime) -> list[Sample]:
        k = _key(promql, at)
        if k not in self.data:
            raise MetricsError(f"no fixture for query at {at.isoformat()}: {' '.join(promql.split())[:300]}")
        return [Sample(r["labels"], r["value"]) for r in self.data[k]["result"]]


def scalar(samples: list[Sample]) -> float | None:
    """Single value of an aggregated query, None when there is no data."""
    if not samples:
        return None
    return samples[0].value
