"""ArtifactStore interface and the filesystem implementation (v1, a PVC in-cluster; S3-compatible later).

Layout (relative to the root):

    {cluster}/_cluster/reports/{date}/{report_name}.md
    {cluster}/{namespace}/{app}/scans/{date}/{hour}.json
    {cluster}/{namespace}/{app}/reviews/{job_id}/analysis.json | verdict.md | charts/*.png
    {cluster}/{namespace}/{app}/investigations/{job_id}/brief.json | evidence/{id}.json | scripts/* | ...
"""

from __future__ import annotations

import json
import logging
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from deploy_impact.scope import Scope

log = logging.getLogger(__name__)

Kind = Literal["scans", "reviews", "investigations", "reports"]


class RetentionDays(BaseModel):
    """Retention per artifact kind; defaults per kind below."""

    scans: int = 30
    reviews: int = 90
    investigations: int = 90
    reports: int = 180


class ArtifactError(Exception):
    """Raised for invalid artifact paths (e.g. attempts to escape the scope directory)."""


class ArtifactStore(Protocol):
    """Stores artifacts addressed by (scope, kind, key, name). Keys and names are relative POSIX paths."""

    def write_bytes(self, scope: Scope, kind: Kind, key: str, name: str, data: bytes) -> str: ...
    def write_json(self, scope: Scope, kind: Kind, key: str, name: str, obj: Any) -> str: ...
    def write_text(self, scope: Scope, kind: Kind, key: str, name: str, text: str) -> str: ...
    def read_bytes(self, ref: str) -> bytes: ...
    def list(self, scope: Scope, kind: Kind, key: str = "") -> list[str]: ...
    def cleanup(self, retention: RetentionDays, now: datetime | None = None) -> int: ...


def _safe_rel(p: str) -> PurePosixPath:
    rel = PurePosixPath(p)
    if not p or rel.is_absolute() or not rel.parts or any(part in ("..", ".") for part in rel.parts):
        raise ArtifactError(f"invalid artifact path {p!r}")
    return rel


class FilesystemArtifactStore:
    """Filesystem implementation. Returned refs are paths relative to the root, stable across restarts.

    Args:
        root: base directory (a PVC mount in-cluster, `artifacts/` locally).
    """

    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()

    def _dir(self, scope: Scope, kind: Kind, key: str) -> Path:
        d = (
            self.root.joinpath(*scope.path_parts(), kind, *_safe_rel(key).parts)
            if key
            else self.root.joinpath(*scope.path_parts(), kind)
        )
        if self.root not in d.resolve().parents and d.resolve() != self.root:
            raise ArtifactError(f"path escapes artifact root: {d}")
        return d

    def _write(self, scope: Scope, kind: Kind, key: str, name: str, data: bytes) -> str:
        d = self._dir(scope, kind, key)
        target = d.joinpath(*_safe_rel(name).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(target)  # atomic: readers never see half-written artifacts
        return str(target.relative_to(self.root))

    def write_bytes(self, scope: Scope, kind: Kind, key: str, name: str, data: bytes) -> str:
        return self._write(scope, kind, key, name, data)

    def write_json(self, scope: Scope, kind: Kind, key: str, name: str, obj: Any) -> str:
        return self._write(
            scope, kind, key, name, json.dumps(obj, indent=1, default=str, sort_keys=True).encode()
        )

    def write_text(self, scope: Scope, kind: Kind, key: str, name: str, text: str) -> str:
        return self._write(scope, kind, key, name, text.encode())

    def read_bytes(self, ref: str) -> bytes:
        return self.root.joinpath(*_safe_rel(ref).parts).read_bytes()

    def list(self, scope: Scope, kind: Kind, key: str = "") -> list[str]:
        d = self._dir(scope, kind, key)
        if not d.exists():
            return []
        return sorted(str(p.relative_to(self.root)) for p in d.rglob("*") if p.is_file())

    def cleanup(self, retention: RetentionDays, now: datetime | None = None) -> int:
        """Delete artifact directories older than their kind's retention. Returns the number removed.

        Age is the directory's mtime (dated dirs for scans/reports, job dirs for reviews/investigations).
        """
        now = now or datetime.now(UTC)
        removed = 0
        for kind in ("scans", "reviews", "investigations", "reports"):
            cutoff = (now - timedelta(days=getattr(retention, kind))).timestamp()
            for kind_dir in (
                self.root.glob(f"*/*/*/{kind}") if kind != "reports" else self.root.glob(f"*/*/{kind}")
            ):
                for entry in kind_dir.iterdir():
                    if entry.is_dir() and entry.stat().st_mtime < cutoff:
                        shutil.rmtree(entry)
                        removed += 1
                        log.info("artifact cleanup removed %s", entry.relative_to(self.root))
        return removed


def today_key(now: datetime | None = None) -> str:
    """Date directory name used for scans and reports (UTC)."""
    return (now or datetime.now(UTC)).date().isoformat()
