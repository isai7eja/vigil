"""Findings contract (`submit_findings` input) and the deterministic evidence validator (plan 2.9).

Rules, applied after the run and before anything is published:
- every finding references at least one evidence id recorded in THIS run;
- every entry in `numbers` matches a value in the referenced evidence (relative tolerance, plus the unit
  scale the agent declared: `%`, `MiB`, `ms`, `millicores`, ...);
- every number written in a claim matches the referenced evidence or the brief (small counts exempt);
- every URL comes from a tool result of this run or from the brief.
Invalid findings, suspected changes and next steps are dropped and logged with the reason. No valid findings
means `no_findings`: only the deterministic verdict is published.
"""

from __future__ import annotations

import logging
import math
import re
from typing import Literal

from pydantic import BaseModel, Field

from deploy_impact.tools.evidence import Evidence, links_in, numbers_in

log = logging.getLogger(__name__)
_URL = re.compile(r"https?://[^\s\"'<>)\]]+")
_TEXT_NUMBER = re.compile(r"(?<![\w.:/-])-?\d+(?:\.\d+)?(?![\w.])")

_KIB, _MIB, _GIB = 1024.0, 1024.0**2, 1024.0**3
UNIT_SCALES: dict[str, list[float]] = {
    "%": [100.0],
    "percent": [100.0],
    "kib": [1 / _KIB],
    "mib": [1 / _MIB],
    "gib": [1 / _GIB],
    "kb": [1e-3],
    "mb": [1e-6],
    "gb": [1e-9],
    "ms": [1e3],
    "us": [1e6],
    "m": [1e3],
    "millicores": [1e3],
    "mcpu": [1e3],
    "per_minute": [60.0],
    "rpm": [60.0],
}


class Number(BaseModel):
    name: str
    value: float
    unit: str = ""


class Finding(BaseModel):
    claim: str = Field(min_length=1)
    severity: Literal["high", "medium", "low", "info"]
    evidence_ids: list[str] = Field(default_factory=list)
    numbers: list[Number] = Field(default_factory=list)


class SuspectedChange(BaseModel):
    url: str
    reason: str


class FindingsIn(BaseModel):
    """What the agent submits. Validated for shape here; for truth by `validate_findings`."""

    summary: str
    findings: list[Finding] = Field(default_factory=list)
    suspected_changes: list[SuspectedChange] = Field(default_factory=list)
    next_steps: list[str] = Field(default_factory=list)
    proposed_playbooks: list[str] = Field(default_factory=list)


class Dropped(BaseModel):
    item: str
    reasons: list[str]


class ValidatedFindings(BaseModel):
    summary: str
    findings: list[Finding]
    suspected_changes: list[SuspectedChange]
    next_steps: list[str]
    proposed_playbooks: list[str]
    dropped: list[Dropped]

    @property
    def has_findings(self) -> bool:
        return bool(self.findings)


def _matches(claimed: float, candidates: list[float], unit: str, tolerance: float) -> bool:
    scales = [1.0, *UNIT_SCALES.get(unit.strip().lower(), [])]
    for c in candidates:
        for f in scales:
            target = c * f
            if math.isclose(claimed, target, rel_tol=tolerance, abs_tol=tolerance * 1e-3):
                return True
    return False


def _text_numbers(text: str, exempt_max_int: int) -> list[float]:
    out = []
    for raw in _TEXT_NUMBER.findall(text):
        v = float(raw)
        if v.is_integer() and abs(v) <= exempt_max_int:
            continue
        out.append(v)
    return out


def validate_findings(
    submitted: FindingsIn,
    evidence: dict[str, Evidence],
    brief_numbers: list[float],
    brief_links: list[str],
    tolerance: float,
    exempt_max_int: int,
) -> ValidatedFindings:
    """Keep only what the run's evidence backs (see module docstring).

    Args:
        evidence: this run's evidence records by id (from `load_evidence`).
        brief_numbers / brief_links: what the detector already told the agent (always citable).
        tolerance: relative tolerance for number matching (0.01 = 1%).
        exempt_max_int: integers up to this value in prose are not checked (counts such as "3 pods").
    """
    known_links = set(brief_links) | {u for ev in evidence.values() for u in ev.links}
    all_numbers = brief_numbers + [n for ev in evidence.values() for n in ev.numbers]
    dropped: list[Dropped] = []
    kept: list[Finding] = []
    for f in submitted.findings:
        reasons: list[str] = []
        evs = [evidence[i] for i in f.evidence_ids if i in evidence]
        unknown = [i for i in f.evidence_ids if i not in evidence]
        if not f.evidence_ids:
            reasons.append("no evidence ids")
        if unknown:
            reasons.append(f"unknown evidence ids {unknown}")
        backing = brief_numbers + [n for ev in evs for n in ev.numbers]
        for n in f.numbers:
            if not _matches(n.value, [x for ev in evs for x in ev.numbers], n.unit, tolerance):
                reasons.append(f"number {n.name}={n.value}{n.unit} not in referenced evidence")
        for v in _text_numbers(f.claim, exempt_max_int):
            declared = [n.value for n in f.numbers]
            if not _matches(v, backing + declared, "", tolerance):
                reasons.append(f"number {v:g} in claim not backed by evidence")
        for u in _URL.findall(f.claim):
            if u not in known_links:
                reasons.append(f"url {u} not from a tool result")
        if reasons:
            dropped.append(Dropped(item=f"finding: {f.claim[:120]}", reasons=reasons))
        else:
            kept.append(f)
    validated = [n.value for f in kept for n in f.numbers]  # already checked with their units
    all_numbers = all_numbers + validated
    changes = []
    for c in submitted.suspected_changes:
        if c.url in known_links:
            changes.append(c)
        else:
            dropped.append(Dropped(item=f"suspected change {c.url}", reasons=["url not from a tool result"]))
    steps = []
    for s in submitted.next_steps:
        bad = [u for u in _URL.findall(s) if u not in known_links]
        bad_n = [v for v in _text_numbers(s, exempt_max_int) if not _matches(v, all_numbers, "", tolerance)]
        if bad or bad_n:
            dropped.append(Dropped(item=f"next step: {s[:120]}", reasons=[f"unbacked {bad + bad_n}"]))
        else:
            steps.append(s)
    playbooks = [p for p in submitted.proposed_playbooks if p in known_links]
    dropped += [
        Dropped(item=f"proposed playbook {p}", reasons=["url not from a tool result"])
        for p in submitted.proposed_playbooks
        if p not in known_links
    ]
    summary = submitted.summary
    if [
        v for v in _text_numbers(summary, exempt_max_int) if not _matches(v, all_numbers, "", tolerance)
    ] or any(u not in known_links for u in _URL.findall(summary)):
        dropped.append(Dropped(item=f"summary: {summary[:120]}", reasons=["unbacked number or url"]))
        summary = kept[0].claim if kept else ""
    for d in dropped:
        log.warning("validator dropped %s: %s", d.item, "; ".join(d.reasons))
    return ValidatedFindings(
        summary=summary,
        findings=kept,
        suspected_changes=changes,
        next_steps=steps,
        proposed_playbooks=playbooks,
        dropped=dropped,
    )


def brief_backing(brief: dict[str, object]) -> tuple[list[float], list[str]]:
    """Numbers and links the brief already contains (citable without a tool call)."""
    return numbers_in(brief), links_in(brief)
