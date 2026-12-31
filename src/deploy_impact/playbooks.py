"""Playbook library (plan 2.8): `global/`, `clusters/{cluster}/`, `apps/{cluster}/{ns}/{app}/`; the narrowest
scope wins for the same name (app → cluster → global). Read-only for the agent; proposals go to artifacts."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from deploy_impact.scope import Scope

INPUT_TYPES: dict[str, type] = {"str": str, "int": int, "float": float, "bool": bool}


class PlaybookError(ValueError):
    """Unknown playbook or invalid inputs (message goes back to the agent)."""


class Playbook(BaseModel):
    """playbook.yaml: name, typed inputs and the human approver (no approver, not runnable)."""

    name: str
    description: str
    inputs: dict[str, str] = Field(default_factory=dict)
    outputs: dict[str, Any] = Field(default_factory=dict)
    scope: str = "global"
    tags: list[str] = Field(default_factory=list)
    version: int = 1
    author: Literal["human", "agent"] = "human"
    approved_by: str
    path: str = ""

    def code(self) -> str:
        return (Path(self.path) / "run.py").read_text()

    def check_inputs(self, given: dict[str, Any]) -> dict[str, Any]:
        unknown = set(given) - set(self.inputs)
        if unknown:
            raise PlaybookError(f"unknown inputs {sorted(unknown)}; expected {self.inputs}")
        out = {}
        for k, t in self.inputs.items():
            if k not in given:
                continue
            want = INPUT_TYPES.get(t)
            if want is None or not isinstance(given[k], want) or (want is int and isinstance(given[k], bool)):
                raise PlaybookError(f"input {k} must be {t}")
            out[k] = given[k]
        return out


def _dirs(root: Path, scope: Scope) -> list[Path]:
    """Search order, broadest first, so later (narrower) entries override earlier ones by name."""
    out = [root / "global", root / "clusters" / scope.cluster]
    if scope.namespace and scope.app:
        out.append(root / "apps" / scope.cluster / scope.namespace / scope.app)
    return out


def resolve(root: Path, scope: Scope) -> dict[str, Playbook]:
    """Playbooks visible in `scope`: global, then cluster, namespace and app dirs; the narrowest name wins."""
    found: dict[str, Playbook] = {}
    for d in _dirs(root, scope):
        if not d.is_dir():
            continue
        for manifest in sorted(d.glob("*/playbook.yaml")):
            pb = Playbook.model_validate(
                yaml.safe_load(manifest.read_text()) | {"path": str(manifest.parent)}
            )
            if (manifest.parent / "run.py").exists():
                found[pb.name] = pb
    return found
