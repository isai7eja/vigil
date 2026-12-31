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


@dataclass(frozen=True)
class RangeSeries:
    """One series of a range query: (unix seconds, value) points, NaN/Inf dropped."""

    labels: dict[str, str]
    points: list[tuple[float, float]]


class MetricsSource(Protocol):
    def query(self, promql: str, at: datetime) -> list[Sample]: ...


class RangeSource(Protocol):
    """Range queries, used only by the agent's `promql_query` tool (checks stay on instant queries)."""

    def query_range(self, promql: str, start: datetime, end: datetime, step_s: int) -> list[RangeSeries]: ...


def _key(promql: str, at: datetime) -> str:
    norm = " ".join(promql.split())
    return hashlib.sha256(f"{norm}@{int(at.timestamp())}".encode()).hexdigest()[:24]


def _range_key(promql: str, start: datetime, end: datetime, step_s: int) -> str:
    return _key(f"{promql}|{int(start.timestamp())}|{step_s}", end)


def _parse_range(payload: dict[str, Any]) -> list[RangeSeries]:
    if payload.get("status") != "success":
        raise MetricsError(f"{payload.get('errorType')}: {payload.get('error')}")
    out = []
    for r in payload["data"]["result"]:
        pts = [(float(t), float(v)) for t, v in r["values"]]
        out.append(
            RangeSeries(dict(r["metric"]), [(t, v) for t, v in pts if not (math.isnan(v) or math.isinf(v))])
        )
    return out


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

    def query_range(self, promql: str, start: datetime, end: datetime, step_s: int) -> list[RangeSeries]:
        try:
            r = self.client.post(
                f"{self.url}/api/v1/query_range",
                data={
                    "query": promql,
                    "start": f"{start.timestamp():.3f}",
                    "end": f"{end.timestamp():.3f}",
                    "step": str(step_s),
                },
            )
        except httpx.HTTPError as e:
            raise MetricsError(f"prometheus unreachable: {e}") from e
        if r.status_code >= 500:
            raise MetricsError(f"prometheus HTTP {r.status_code}: {r.text[:200]}")
        try:
            return _parse_range(r.json())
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


class RecordingRangeSource:
    """Range-query counterpart of RecordingSource (agent tool fixtures)."""

    def __init__(self, inner: RangeSource, path: Path):
        self.inner, self.path = inner, path
        self.data: dict[str, dict[str, Any]] = json.loads(path.read_text()) if path.exists() else {}

    def query_range(self, promql: str, start: datetime, end: datetime, step_s: int) -> list[RangeSeries]:
        res = self.inner.query_range(promql, start, end, step_s)
        self.data[_range_key(promql, start, end, step_s)] = {
            "query": " ".join(promql.split()),
            "start": start.astimezone(UTC).isoformat(),
            "end": end.astimezone(UTC).isoformat(),
            "step": step_s,
            "result": [{"labels": r.labels, "points": r.points} for r in res],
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

    def query_range(self, promql: str, start: datetime, end: datetime, step_s: int) -> list[RangeSeries]:
        k = _range_key(promql, start, end, step_s)
        if k not in self.data:
            raise MetricsError(
                f"no range fixture for query ending {end.isoformat()}: {' '.join(promql.split())[:300]}"
            )
        return [RangeSeries(r["labels"], [(t, v) for t, v in r["points"]]) for r in self.data[k]["result"]]


def scalar(samples: list[Sample]) -> float | None:
    """Single value of an aggregated query, None when there is no data."""
    if not samples:
        return None
    return samples[0].value
