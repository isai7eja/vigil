"""Publishers: stdout, markdown file, Slack webhook, Jira comment, GitHub PR comment.

D10: in dev only stdout + files are enabled. Slack/Jira/GitHub publishers are implemented but disabled unless
explicitly enabled in config with a target; they never run against real targets by default.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx

from deploy_impact.config import Config

log = logging.getLogger(__name__)


class Publisher(Protocol):
    name: str

    def publish(self, title: str, text: str, analysis: dict[str, Any]) -> str | None: ...


class StdoutPublisher:
    name = "stdout"

    def publish(self, title: str, text: str, analysis: dict[str, Any]) -> str | None:
        print(text, flush=True)
        return None


def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", s).strip("_")[:120]


class FilePublisher:
    name = "file"

    def __init__(self, directory: str):
        self.dir = Path(directory)

    def publish(self, title: str, text: str, analysis: dict[str, Any]) -> str | None:
        self.dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        base = self.dir / f"{stamp}-{_slug(title)}"
        base.with_suffix(".md").write_text(text)
        base.with_suffix(".json").write_text(json.dumps(analysis, indent=1, default=str))
        return str(base.with_suffix(".md"))


class SlackPublisher:
    name = "slack"

    def __init__(self, webhook_url: str):
        self.url = webhook_url

    def publish(self, title: str, text: str, analysis: dict[str, Any]) -> str | None:
        r = httpx.post(self.url, json={"text": f"*{title}*\n{text[:35000]}"}, timeout=10)
        r.raise_for_status()
        return "slack:ok"


class JiraPublisher:
    name = "jira"

    def __init__(self, base_url: str, issue_key: str):
        self.base_url, self.issue_key = base_url.rstrip("/"), issue_key

    def publish(self, title: str, text: str, analysis: dict[str, Any]) -> str | None:
        keys = (analysis.get("code_changes") or {}).get("jira_keys") or (
            [self.issue_key] if self.issue_key else []
        )
        auth = (os.environ.get("JIRA_USER", ""), os.environ.get("JIRA_TOKEN", ""))
        out = []
        for key in keys:
            r = httpx.post(
                f"{self.base_url}/rest/api/2/issue/{key}/comment",
                json={"body": f"{title}\n\n{text}"},
                auth=auth,
                timeout=15,
            )
            r.raise_for_status()
            out.append(key)
        return f"jira:{','.join(out)}" if out else None


class GitHubPRPublisher:
    name = "github_pr"

    def __init__(self, repo: str):
        self.repo = repo

    def publish(self, title: str, text: str, analysis: dict[str, Any]) -> str | None:
        prs = (analysis.get("code_changes") or {}).get("pr_numbers") or []
        token = os.environ.get("GITHUB_TOKEN", "")
        done = []
        for n in prs:
            r = httpx.post(
                f"https://api.github.com/repos/{self.repo}/issues/{n}/comments",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                json={"body": f"### {title}\n\n{text}"},
                timeout=15,
            )
            r.raise_for_status()
            done.append(str(n))
        return f"github:{','.join(done)}" if done else None


def make_publishers(cfg: Config, names: list[str]) -> list[Publisher]:
    out: list[Publisher] = []
    pc = cfg.publishers
    for n in names:
        p = pc.get(n)
        extra = (p.model_extra or {}) if p else {}
        if n == "stdout":
            out.append(StdoutPublisher())
        elif n == "file":
            out.append(FilePublisher(extra.get("dir", "reports")))
        elif p is None or not p.enabled:
            log.info("publisher %s disabled in config; skipped", n)
        elif n == "slack" and extra.get("webhook_url"):
            out.append(SlackPublisher(extra["webhook_url"]))
        elif n == "jira" and extra.get("base_url"):
            out.append(JiraPublisher(extra["base_url"], extra.get("issue_key", "")))
        elif n == "github_pr" and cfg.git.github_repo:
            out.append(GitHubPRPublisher(cfg.git.github_repo))
        else:
            log.warning("publisher %s enabled but has no target configured; skipped", n)
    return out


def publish_all(
    publishers: list[Publisher], title: str, text: str, analysis: dict[str, Any]
) -> dict[str, str]:
    """Publish to every target; one failing publisher never stops the others."""
    results: dict[str, str] = {}
    for p in publishers:
        try:
            results[p.name] = p.publish(title, text, analysis) or "ok"
        except Exception as e:
            log.warning("publisher %s failed: %s", p.name, e)
            results[p.name] = f"error: {e}"
    return results
