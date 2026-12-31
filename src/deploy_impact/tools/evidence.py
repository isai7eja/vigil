"""Evidence records (plan 2.11): every data-returning agent tool stores what it returned, once.

An evidence record holds id, run id, scope, kind, parameters, the result artifact ref, the numbers found in
the result and any links. Records live at `investigations/{job_id}/evidence/{id}.json` in the artifact
store. The validator (findings.py) later checks every number and URL in the agent's findings against them.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field

from deploy_impact.artifacts.store import ArtifactStore
from deploy_impact.scope import Scope

EVIDENCE_DIR = "evidence"
AUDIT_DIR = "audit"
_URL = re.compile(r"https?://[^\s\"'<>)\]]+")
# Numbers in tool text, including ones with a unit attached ("256Mi", "143MB"); not inside words or versions.
_NUMBER_IN_TEXT = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?!\.?\d)")


class Evidence(BaseModel):
    id: str
    run_id: str
    scope: Scope
    kind: str
    params: dict[str, Any]
    result_ref: str
    numbers: list[float] = Field(default_factory=list)
    links: list[str] = Field(default_factory=list)
    citable: bool = (
        True  # False: numbers may come from the agent itself (notes, own scripts, PromQL literals)
    )
    created_at: datetime


def numbers_in(obj: Any, out: list[float] | None = None) -> list[float]:
    """Every finite number in a JSON-like value, including numbers written inside strings."""
    acc: list[float] = [] if out is None else out
    if isinstance(obj, bool):
        return acc
    if isinstance(obj, int | float):
        if math.isfinite(obj):
            acc.append(float(obj))
    elif isinstance(obj, str):
        acc.extend(float(m) for m in _NUMBER_IN_TEXT.findall(obj))
    elif isinstance(obj, dict):
        for v in obj.values():
            numbers_in(v, acc)
    elif isinstance(obj, list | tuple):
        for v in obj:
            numbers_in(v, acc)
    return acc


def links_in(obj: Any) -> list[str]:
    """Every http(s) URL in a JSON-like value."""
    return sorted(set(_URL.findall(json.dumps(obj, default=str))))


class EvidenceRecorder:
    """Writes evidence and audit records for one investigation run.

    Args:
        artifacts: artifact store.
        scope: the run's scope (records are stored under it).
        job_id: the investigation job id (artifact key).
        run_id: id of this agent run (an investigation retried after a crash gets a new run id).
    """

    def __init__(self, artifacts: ArtifactStore, scope: Scope, job_id: str, run_id: str):
        self.artifacts, self.scope, self.job_id, self.run_id = artifacts, scope, job_id, run_id
        self._seq = 0

    def _id(self, kind: str, params: dict[str, Any]) -> str:
        self._seq += 1
        raw = f"{self.run_id}|{self._seq}|{kind}|{json.dumps(params, sort_keys=True, default=str)}"
        return "ev_" + hashlib.sha256(raw.encode()).hexdigest()[:12]

    def record(
        self,
        kind: str,
        params: dict[str, Any],
        result: Any,
        numbers: list[float] | None = None,
        citable: bool = True,
    ) -> Evidence:
        """Store `result` and its evidence record; returns the record (its id goes back to the agent)."""
        eid = self._id(kind, params)
        ref = self.artifacts.write_json(
            self.scope, "investigations", self.job_id, f"{EVIDENCE_DIR}/{eid}.result.json", result
        )
        ev = Evidence(
            id=eid,
            run_id=self.run_id,
            scope=self.scope,
            kind=kind,
            params=params,
            result_ref=ref,
            numbers=numbers if numbers is not None else numbers_in(result),
            links=links_in(result),
            citable=citable,
            created_at=datetime.now(UTC),
        )
        self.artifacts.write_json(
            self.scope,
            "investigations",
            self.job_id,
            f"{EVIDENCE_DIR}/{eid}.json",
            ev.model_dump(mode="json"),
        )
        return ev

    def audit(self, kind: str, entry: dict[str, Any]) -> str:
        """Audit trail for kubectl / node / script calls, including rejected ones (plan 2.16 layer 4)."""
        self._seq += 1
        return self.artifacts.write_json(
            self.scope,
            "investigations",
            self.job_id,
            f"{AUDIT_DIR}/{self._seq:04d}_{kind}.json",
            {"run_id": self.run_id, "kind": kind, "at": datetime.now(UTC).isoformat(), **entry},
        )


def load_evidence(artifacts: ArtifactStore, scope: Scope, job_id: str, run_id: str) -> dict[str, Evidence]:
    """All evidence records of one run, by id (records of other runs are ignored)."""
    out: dict[str, Evidence] = {}
    for ref in artifacts.list(scope, "investigations", f"{job_id}/{EVIDENCE_DIR}"):
        if ref.endswith(".result.json") or not ref.endswith(".json"):
            continue
        ev = Evidence.model_validate_json(artifacts.read_bytes(ref))
        if ev.run_id == run_id:
            out[ev.id] = ev
    return out
