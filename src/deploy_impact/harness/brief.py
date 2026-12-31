"""Investigation brief: what the agent is asked, built only from the flag and stored records."""

from __future__ import annotations

from typing import Any

from deploy_impact.detector.flags import Flag

TASK = "Explain the cause, assess the impact, recommend next steps. Finish with submit_findings."
FOLLOW_UP_TASK = (
    "Answer the follow-up question from the investigation's Slack thread, using fresh tool evidence. "
    "The previous findings are context, not evidence. Finish with submit_findings."
)
PLAYBOOK_HINTS: dict[str, list[str]] = {
    "memory": ["memory-growth-per-version", "oom-timeline"],  # memory_forecast and oom_burst both land here
    "cpu": ["cpu-per-request-by-endpoint", "throttling-vs-limits"],
    "availability": ["oom-timeline"],
    "storage": ["pvc-fill-forecast"],
}


def build_brief(
    flag: Flag,
    job_id: str,
    prompt_version: str,
    links: dict[str, str] | None = None,
    follow_up: dict[str, Any] | None = None,
    feedback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Structured brief. `facts` are the detector's numbers verbatim; the agent may cite them.

    `follow_up` (question from Slack + previous findings) and `feedback` (reactions on earlier
    investigations of this fingerprint) are context only: the validator never accepts numbers from them.
    """
    brief = {
        "job_id": job_id,
        "prompt_version": prompt_version,
        "trigger": flag.trigger,
        "source": flag.source,
        "family": flag.family,
        "metric": flag.metric,
        "scope": flag.scope.model_dump(),
        "observed_at": flag.observed_at.isoformat(),
        "summary": flag.summary,
        "facts": flag.facts,
        "parent_job_id": flag.parent_job_id,
        "links": links or {},
        "playbooks": PLAYBOOK_HINTS.get(flag.family, []),
        "task": FOLLOW_UP_TASK if follow_up else TASK,
    }
    if follow_up:
        brief["follow_up"] = follow_up
    if feedback:
        brief["feedback"] = feedback
    return brief


def prompt_version(prompt_text: str) -> str:
    """`<!-- prompt-version: N -->` on the first line; recorded with every run."""
    first = prompt_text.splitlines()[0] if prompt_text else ""
    if "prompt-version:" in first:
        return first.split("prompt-version:", 1)[1].strip(" ->")
    return "unversioned"
