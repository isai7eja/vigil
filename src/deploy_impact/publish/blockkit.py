"""Slack Block Kit message for investigations. The file publisher writes exactly this JSON to
`investigations/{job_id}/slack_message.json`; a real Slack post would send the same blocks.

Every number shown comes from validated findings (or the detector's facts); nothing is recomputed here.
"""

from __future__ import annotations

from typing import Any

from deploy_impact.harness.runner import RunResult
from deploy_impact.store.db import Job
from deploy_impact.tools.findings import ValidatedFindings

SEVERITY_ICON = {"high": ":red_circle:", "medium": ":large_orange_circle:", "low": ":large_yellow_circle:",
                 "info": ":white_circle:"}  # fmt: skip
STATE_HEADLINE = {
    "published": "Investigation findings",
    "no_findings": "Investigation found nothing it could prove",
    "budget_exceeded": "Investigation skipped: budget exceeded",
    "rejected": "Investigation refused: agent identity not read-only",
    "failed": "Investigation failed",
}
ANSWERED_STATES = ("published", "no_findings")  # a follow-up that ran; else the state headline says why not
MAX_TEXT = 2900  # Slack section text limit is 3000 characters


def esc(text: Any) -> str:
    """Slack mrkdwn escaping for agent- or user-provided text: no `<!channel>`, `<@user>` or disguised links."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text[:MAX_TEXT]}}


def _number(n: Any) -> str:
    unit = f" {n.unit}" if n.unit else ""
    return f"`{esc(n.name)}` = {n.value:g}{esc(unit)}"


def render(
    job: Job,
    v: ValidatedFindings | None,
    run: RunResult | None,
    charts: list[str],
    channel: str,
    thread_ts: str | None = None,
) -> dict[str, Any]:
    """Block Kit payload: headline, severity, findings with numbers, charts, links, next steps, footer.

    With `thread_ts` it is a reply in that thread (a follow-up answer), quoting the question it answers.
    """
    flag = job.spec.get("flag", {})
    scope = "/".join(p for p in (job.cluster, job.namespace, job.app) if p)
    follow_up = job.spec.get("follow_up")
    answered = follow_up and job.state in ANSWERED_STATES
    headline = "Follow-up answer" if answered else STATE_HEADLINE.get(job.state, job.state)
    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": f"{headline}: {job.app}"[:150]}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": f"*{scope}* · trigger `{flag.get('trigger')}` · {esc(flag.get('summary', ''))}"[:MAX_TEXT]}]},
    ]  # fmt: skip
    if follow_up:
        # every line quoted: an unquoted later line would look like the bot's own text (e.g. a fake finding)
        question = str(follow_up.get("question", ""))
        blocks.append(_section("\n".join(f"> {esc(line)}" for line in question.splitlines() or [""])))
    if v is not None and v.summary:
        blocks.append(_section(f"*Summary:* {esc(v.summary)}"))
    for f in v.findings if v else []:
        nums = "\n".join(_number(n) for n in f.numbers)
        evid = ", ".join(f"`{esc(e)}`" for e in f.evidence_ids)
        blocks.append(
            _section(
                f"{SEVERITY_ICON[f.severity]} *{f.severity}*: {esc(f.claim)}\n{nums}\n_evidence: {evid}_"
            )
        )
    if charts:
        blocks.append(_section("*Charts:* " + ", ".join(f"`{c.rsplit('/', 1)[-1]}`" for c in charts)))
    # the url is a validated link; "|" and ">" would end the link markup early
    links = [f"<{esc(c.url).replace('|', '%7C')}|{esc(c.reason).replace('|', '/')}>"
             for c in (v.suspected_changes if v else [])]  # fmt: skip
    if links:
        blocks.append(_section("*Suspected changes:*\n" + "\n".join(f"• {link}" for link in links)))
    if v is not None and v.next_steps:
        blocks.append(_section("*Next steps:*\n" + "\n".join(f"• {esc(s)}" for s in v.next_steps)))
    if job.state != "published" and job.error:
        blocks.append(_section(f"_{esc(job.error)}_. The deterministic verdict stands on its own."))
    if v is not None and v.dropped:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f"{len(v.dropped)} unbacked item(s) dropped by the evidence validator"}]})  # fmt: skip
    footer = f"job `{job.id}`"
    if run is not None:
        footer += f" · runner {run.runner} · model {run.model} · {run.turns} turns · {run.cost_usd:.4f} USD"
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": footer}]})
    msg = {
        "channel": channel,
        "text": f"{headline}: {scope}",
        "blocks": blocks,
        "attachments_to_upload": charts,
    }
    if thread_ts:
        msg["thread_ts"] = thread_ts
    return msg
