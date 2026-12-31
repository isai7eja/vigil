"""Image → source commit (D2) and code references via a GitProvider (D3: GitHub first, local repo for dev).

Never fails a job: if a SHA can't be resolved, the verdict is produced without code references.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from typing import Any, Protocol

import httpx

from deploy_impact.config import Config

log = logging.getLogger(__name__)
PR_RE = re.compile(r"(?:Merge pull request #|\(#)(\d+)\)?")


def image_tag(image: str | None) -> str | None:
    if not image or ":" not in image.rsplit("/", 1)[-1]:
        return None
    return image.rsplit(":", 1)[1].split("@")[0]


def sha_from_image(cfg: Config, image: str | None) -> str | None:
    """Tag regex first (e.g. v1.4.0-a1b2c3d); the OCI-label fallback needs registry access (see oci_revision)."""
    tag = image_tag(image)
    if tag:
        m = re.match(cfg.image_sha_regex, tag)
        if m:
            return m.group("sha")
    return oci_revision(image)


def oci_revision(image: str | None) -> str | None:
    """Read `org.opencontainers.image.revision` from the image config via the registry API (anonymous)."""
    if not image or os.environ.get("DEPLOY_IMPACT_NO_REGISTRY"):
        return None
    try:
        ref = image if "/" in image.split(":")[0] else f"library/{image}"
        host, _, rest = ref.partition("/")
        if "." not in host and ":" not in host:
            host, rest = "registry-1.docker.io", ref
        repo, _, tag = rest.partition(":")
        tag = tag or "latest"
        with httpx.Client(timeout=5, trust_env=False) as c:
            r = c.get(
                f"https://{host}/v2/{repo}/manifests/{tag}",
                headers={
                    "Accept": "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json"
                },
            )
            if r.status_code != 200:
                return None
            digest = r.json()["config"]["digest"]
            cfgblob = c.get(f"https://{host}/v2/{repo}/blobs/{digest}").json()
            return (cfgblob.get("config", {}).get("Labels") or {}).get("org.opencontainers.image.revision")
    except Exception as e:  # registry unreachable / auth required → no code refs
        log.info("OCI revision lookup failed for %s: %s", image, e)
        return None


_SHA = re.compile(r"^[0-9a-fA-F]{4,40}$")


class GitProvider(Protocol):
    def compare(self, old_sha: str, new_sha: str) -> dict[str, Any]: ...
    def read_file(self, sha: str, path: str, max_bytes: int) -> str: ...


def check_ref(sha: str, path: str | None = None) -> None:
    """Agent-supplied refs: hex SHAs only, relative paths without `..` (no option or path injection)."""
    if not _SHA.match(sha):
        raise ValueError(f"not a commit sha: {sha!r}")
    if path is not None and (path.startswith(("/", "-")) or ".." in path.split("/") or not path):
        raise ValueError(f"invalid repository path: {path!r}")


class LocalGitProvider:
    """Dev: reads a local clone (`git log old..new`)."""

    def __init__(self, path: str):
        self.path = path

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", self.path, *args], capture_output=True, text=True, check=True, timeout=20
        ).stdout

    def compare(self, old_sha: str, new_sha: str) -> dict[str, Any]:
        log_out = self._git("log", "--format=%H%x1f%s%x1f%an", f"{old_sha}..{new_sha}")
        commits = [
            dict(zip(("sha", "title", "author"), line.split("\x1f"), strict=False))
            for line in log_out.splitlines()
            if line
        ]
        files = [f for f in self._git("diff", "--name-only", old_sha, new_sha).splitlines() if f]
        return {"commits": commits, "files": files, "url": None}

    def read_file(self, sha: str, path: str, max_bytes: int) -> str:
        check_ref(sha, path)
        return self._git("show", f"{sha}:{path}")[:max_bytes]


class GitHubProvider:
    """GitHub REST API. `api` can point at a GitHub-compatible API (Gitea /api/v1 in dev)."""

    def __init__(self, repo: str, token: str | None = None, api: str = "https://api.github.com"):
        self.repo = repo
        self.api = api.rstrip("/")
        self.token = token or os.environ.get("GITHUB_TOKEN", "")

    def compare(self, old_sha: str, new_sha: str) -> dict[str, Any]:
        h = {"Accept": "application/vnd.github+json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        r = httpx.get(
            f"{self.api}/repos/{self.repo}/compare/{old_sha}...{new_sha}",
            headers=h,
            timeout=15,
            trust_env=False,
        )
        r.raise_for_status()
        d = r.json()
        commits = [
            {
                "sha": c["sha"],
                "title": c["commit"]["message"].splitlines()[0],
                "author": c["commit"]["author"]["name"],
            }
            for c in d.get("commits", [])
        ]
        files = [f.get("filename") for f in d.get("files") or [] if f.get("filename")]
        # PRs associated with the head commit range
        prs: list[int] = []
        # PR lookups cost one API call per commit: only with a token (unauthenticated limit is 60/h).
        for c in commits[-20:] if self.token else []:
            pr = httpx.get(
                f"{self.api}/repos/{self.repo}/commits/{c['sha']}/pulls",
                headers=h,
                timeout=15,
                trust_env=False,
            )
            if pr.status_code == 200:
                prs += [p["number"] for p in pr.json()]
        return {"commits": commits, "files": files, "url": d.get("html_url"), "pr_numbers": sorted(set(prs))}

    def read_file(self, sha: str, path: str, max_bytes: int) -> str:
        check_ref(sha, path)
        h = {"Accept": "application/vnd.github.raw+json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        r = httpx.get(
            f"{self.api}/repos/{self.repo}/contents/{path}",
            params={"ref": sha},
            headers=h,
            timeout=15,
            trust_env=False,
        )
        r.raise_for_status()
        return r.text[:max_bytes]


def make_provider(cfg: Config, repo: str | None = None) -> GitProvider | None:
    """Configured provider; `repo` ("org/name", from the deploy-impact/repo annotation) overrides the GitHub repo."""
    if cfg.git.provider == "local" and cfg.git.local_path and os.path.isdir(cfg.git.local_path):
        return LocalGitProvider(cfg.git.local_path)
    if cfg.git.provider == "github" and (repo or cfg.git.github_repo):
        return GitHubProvider(repo or cfg.git.github_repo, api=cfg.git.github_api)
    return None


def code_changes(
    cfg: Config, old_image: str | None, new_image: str | None, repo: str | None = None
) -> dict[str, Any]:
    old_sha, new_sha = sha_from_image(cfg, old_image), sha_from_image(cfg, new_image)
    out: dict[str, Any] = {
        "old_sha": old_sha,
        "new_sha": new_sha,
        "range": None,
        "commits": [],
        "files": [],
        "jira_keys": [],
        "prs": [],
    }
    if not old_sha or not new_sha:
        out["note"] = "source commit not resolvable from image tag or OCI label; no code references"
        return out
    out["range"] = f"{old_sha}..{new_sha}"
    prov = make_provider(cfg, repo)
    if prov is None:
        out["note"] = "no git provider configured"
        return out
    try:
        d = prov.compare(old_sha, new_sha)
    except Exception as e:
        out["note"] = f"git compare failed: {e}"
        return out
    out.update({k: v for k, v in d.items() if v is not None})
    text = " ".join(c["title"] for c in out["commits"])
    out["jira_keys"] = sorted(set(re.findall(cfg.git.jira_key_regex, text)))
    prs = set(d.get("pr_numbers") or []) | {int(m) for m in PR_RE.findall(text)}
    out["pr_numbers"] = sorted(prs)
    out["prs"] = [f"#{n}" for n in sorted(prs)]
    if not out["commits"] and old_sha != new_sha:
        out["note"] = "no commits between the two SHAs (rollback or force-push?)"
    if old_sha == new_sha:
        out["note"] = "same source commit: rebuild / config-only change"
    return out
