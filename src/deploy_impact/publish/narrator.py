"""Narration (Section 2.6). TemplateNarrator is the default and the fallback; narration never blocks a verdict.

LLM narrators only phrase the analyzer JSON. Every number in their text must exist in that JSON
(number-traceability check), otherwise the template text is used.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger(__name__)
PROMPT_FILE = Path(os.environ.get("NARRATOR_PROMPT_FILE", "config/narrator_prompt.md")).resolve()
LLM_TIMEOUT_S = 30

VERDICT_TEXT = {
    "regression": "REGRESSION",
    "improvement": "IMPROVEMENT",
    "no_significant_change": "NO SIGNIFICANT CHANGE",
    "insufficient_data": "INSUFFICIENT DATA",
}


class Narrator(Protocol):
    def narrate(self, analysis: dict[str, Any], focus: str | None = None) -> str: ...


def _fmt(v: float | None, unit: str = "") -> str:
    if v is None:
        return "n/a"
    s = f"{v:,.4f}".rstrip("0").rstrip(".") if abs(v) < 1 else f"{v:,.1f}".rstrip("0").rstrip(".")
    return f"{s}{(' ' + unit) if unit else ''}"


def _change(c: dict[str, Any]) -> str:
    if c["change"] is None:
        return "n/a"
    sign = "+" if c["change"] > 0 else ""
    suffix = {"pct": "%", "pp": " pp", "abs": ""}[c["change_kind"]]
    return f"{sign}{_fmt(c['change'])}{suffix}"


class TemplateNarrator:
    def narrate(self, analysis: dict[str, Any], focus: str | None = None) -> str:
        if analysis.get("kind") == "periodic_report":
            return self._periodic(analysis)
        return self._deploy(analysis)

    def _deploy(self, a: dict[str, Any]) -> str:
        t = a["target"]
        lines = [
            f"## {t['namespace']}/{t['deployment']} — {VERDICT_TEXT.get(a['verdict'], a['verdict'])}",
            "",
            f"`{t['old_image']}` → `{t['new_image']}` · checkpoint {a['checkpoint']} · "
            f"window {a['window_s']}s · evaluated {a['evaluated_at']}",
            "",
        ]
        if a.get("batch_versions"):
            lines += [
                f"**Deploy train** of {len(a['batch_versions'])} versions shipped faster than one review: "
                + " → ".join(f"`{v}`" for v in a["batch_versions"])
                + f", reviewed together against the last stable version `{t['old_image']}`.",
                "",
            ]
        regressions = [c for c in a["checks"] if c["status"] == "regression"]
        if regressions:
            lines.append(
                "**Indicative only — not enough traffic to judge; worse so far:**"
                if a["verdict"] == "insufficient_data"
                else "**What got worse:**"
            )
            for c in regressions:
                lines.append(
                    f"- {c['metric']}: {_fmt(c['baseline'], c['unit'])} → {_fmt(c['candidate'], c['unit'])} "
                    f"({_change(c)}, threshold {_fmt(c['threshold'])}{'%' if c['change_kind'] == 'pct' else ''})"
                    + (f" — {c['note']}" if c["note"] else "")
                )
            lines.append("")
        lines += [
            "| Check | Before | After | Last week | Change | Status |",
            "|---|---|---|---|---|---|",
        ]
        for c in a["checks"]:
            lines.append(
                f"| {c['metric']} | {_fmt(c['baseline'], c['unit'])} | {_fmt(c['candidate'], c['unit'])} | "
                f"{_fmt(c['last_week'], c['unit'])} | {_change(c)} | {c['status']} |"
            )
        b, cw = a["windows"]["baseline"], a["windows"]["candidate"]
        lines += [
            "",
            f"Traffic: before {_fmt(b['requests_total'])} requests ({_fmt(b['rps'])} rps, {len(b['pods'])} pods), "
            f"after {_fmt(cw['requests_total'])} requests ({_fmt(cw['rps'])} rps, {len(cw['pods'])} pods); "
            f"min_requests {a['min_requests']}.",
        ]
        ls = a.get("vs_last_stable")
        if ls:
            worse = [c for c in ls["checks"] if c["status"] == "regression"]
            lines += [
                "",
                f"**vs last stable version** `{ls['image']}`: {VERDICT_TEXT.get(ls['verdict'], ls['verdict'])}.",
            ]
            if not ls.get("comparable", True):
                lines.append(
                    "_Informational only: the last stable version ran for less time than the new one has, so its"
                    " pods were younger (memory is not comparable)._"
                )
            for c in worse:
                lines.append(
                    f"- {c['metric']}: {_fmt(c['baseline'], c['unit'])} → {_fmt(c['candidate'], c['unit'])} ({_change(c)})"
                )
        if a.get("oom_events"):
            lines += ["", "**OOMKilled / eviction events (from the event collector):**"]
            for e in a["oom_events"][:10]:
                lines.append(f"- {e['last_seen']} {e['pod']}: {e['reason']} — {e['message'][:160]}")
        if a.get("right_sizing"):
            lines += [
                "",
                "**Right-sizing (current version only):**",
                "",
                "| Resource | Request now | p95 | Peak | Recommend request | Recommend limit | Savings/month |",
                "|---|---|---|---|---|---|---|",
            ]
            for r in a["right_sizing"]:
                lines.append(
                    f"| {r['resource']} | {_fmt(r['current_request'], r['unit'])} | {_fmt(r['p95'], r['unit'])} | "
                    f"{_fmt(r['peak'], r['unit'])} | {_fmt(r['recommended_request'], r['unit'])} | "
                    f"{_fmt(r['recommended_limit'], r['unit'])} | {_fmt(r['monthly_savings_usd'], 'USD')} |"
                )
            lines.append(f"\n_{a['right_sizing'][0]['basis']}_")
        cc = a.get("code_changes")
        if cc:
            lines += ["", f"**Code changes** ({cc.get('range', '')}):"]
            for c in cc.get("commits", [])[:15]:
                lines.append(f"- `{c['sha'][:7]}` {c['title']}")
            if cc.get("jira_keys"):
                lines.append(f"- Jira: {', '.join(cc['jira_keys'])}")
            if cc.get("prs"):
                lines.append(f"- PRs: {', '.join(cc['prs'])}")
            if cc.get("note"):
                lines.append(f"- {cc['note']}")
        for n in a.get("notes", []):
            lines.append(f"\n> {n}")
        return "\n".join(lines) + "\n"

    def _periodic(self, r: dict[str, Any]) -> str:
        lines = [
            f"# {r['name']} — {r['scope_text']} — window {r['window']}",
            f"_generated {r['generated_at']}_",
            "",
        ]
        for sec in r["sections"]:
            lines += [f"## {sec['title']}", ""]
            if sec.get("summary"):
                lines += [sec["summary"], ""]
            rows = sec.get("rows") or []
            if rows:
                cols = sec["columns"]
                lines.append("| " + " | ".join(c["title"] for c in cols) + " |")
                lines.append("|" + "---|" * len(cols))
                for row in rows:
                    lines.append(
                        "| "
                        + " | ".join(
                            _fmt(row.get(c["key"]), c.get("unit", ""))
                            if isinstance(row.get(c["key"]), int | float) or row.get(c["key"]) is None
                            else str(row.get(c["key"]))
                            for c in cols
                        )
                        + " |"
                    )
                lines.append("")
            elif not sec.get("summary"):
                lines += ["Nothing to report.", ""]
        for n in r.get("notes", []):
            lines.append(f"> {n}")
        return "\n".join(lines) + "\n"


# ---------- LLM narrators (optional) ----------


def build_narration_input(analysis: dict[str, Any], focus: str | None = None) -> str:
    """Single user message shared by every LLM narrator, so prompt, input and tests are identical."""
    msg = "Analyzer output (JSON). Write the report from these numbers only.\n\n"
    msg += json.dumps(analysis, indent=1, sort_keys=True, default=str)
    if focus:
        msg += f"\n\nFocus: {focus}"
    return msg


NUM_RE = re.compile(r"(?<![\w.])[-+]?\d[\d,]*(?:\.\d+)?")


def _numbers(obj: object) -> set[float]:
    out: set[float] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            out |= _numbers(k) | _numbers(v)
    elif isinstance(obj, list):
        for v in obj:
            out |= _numbers(v)
    elif isinstance(obj, bool):
        pass
    elif isinstance(obj, int | float):
        out.add(float(obj))
    elif isinstance(obj, str):
        for m in NUM_RE.findall(obj):
            with contextlib.suppress(ValueError):
                out.add(float(m.replace(",", "")))
    return out


def untraceable_numbers(text: str, analysis: dict[str, Any]) -> list[str]:
    """Numbers in `text` that do not appear in the analysis (allowing display rounding)."""
    known = _numbers(analysis)
    bad = []
    for m in NUM_RE.findall(text):
        v = float(m.replace(",", ""))
        if v in known or abs(v) < 10 and v == int(v):  # small integers: list markers, "p95", counts of items
            continue
        if any(abs(v - k) <= max(0.051, abs(k) * 0.005) or abs(abs(v) - abs(k)) <= 0.051 for k in known):
            continue
        bad.append(m)
    return bad


class _LLMNarrator:
    def __init__(self, model: str, fallback: Narrator | None = None):
        self.model = model
        self.fallback = fallback or TemplateNarrator()

    def _call(self, system_prompt: str, user_msg: str) -> str:  # pragma: no cover - overridden
        raise NotImplementedError

    def narrate(self, analysis: dict[str, Any], focus: str | None = None) -> str:
        try:
            text = self._call(PROMPT_FILE.read_text(), build_narration_input(analysis, focus))
            bad = untraceable_numbers(text, analysis)
            if bad:
                raise ValueError(f"untraceable numbers in narration: {bad[:5]}")
            return text.strip() + "\n"
        except Exception as e:
            log.warning("narrator %s failed, using template: %s", type(self).__name__, e)
            return self.fallback.narrate(analysis, focus)


class ClaudeCodeNarrator(_LLMNarrator):
    """Local laptop / kind only (personal subscription). Never enable in a shared deployment."""

    def _call(self, system_prompt: str, user_msg: str) -> str:
        with tempfile.TemporaryDirectory(prefix="narrator-") as tmp:  # empty dir: no CLAUDE.md/settings/hooks
            p = subprocess.run(
                [
                    "claude",
                    "-p",
                    "--model",
                    self.model,
                    "--tools",
                    "",
                    "--strict-mcp-config",
                    "--mcp-config",
                    '{"mcpServers":{}}',
                    "--system-prompt-file",
                    str(PROMPT_FILE),
                    "--max-turns",
                    "1",
                    "--output-format",
                    "json",
                ],
                input=user_msg,
                capture_output=True,
                text=True,
                cwd=tmp,
                timeout=LLM_TIMEOUT_S,
            )
        if p.returncode != 0:
            raise RuntimeError(f"claude exit {p.returncode}: {p.stderr[:300]}")
        out = json.loads(p.stdout)
        if out.get("is_error") or out.get("subtype", "success") != "success":
            raise RuntimeError(f"claude error result: {str(out)[:300]}")
        result = out["result"]
        if not isinstance(result, str):
            raise RuntimeError(f"claude result is not text: {str(out)[:300]}")
        return result


class ApiNarrator(_LLMNarrator):
    """Messages API via the Anthropic SDK. Stub: not enabled until credits / an approved endpoint exist."""

    def _call(self, system_prompt: str, user_msg: str) -> str:
        import anthropic  # optional dependency, imported only when this narrator is selected

        c = anthropic.Anthropic(timeout=LLM_TIMEOUT_S)
        msg = c.messages.create(
            model=self.model,
            max_tokens=1500,
            system=system_prompt,
            messages=[{"role": "user", "content": user_msg}],
        )
        return "".join(b.text for b in msg.content if b.type == "text")


def make_narrator(kind: str, model: str) -> Narrator:
    if kind == "claude_code":
        return ClaudeCodeNarrator(model)
    if kind == "api":
        return ApiNarrator(model)
    return TemplateNarrator()
