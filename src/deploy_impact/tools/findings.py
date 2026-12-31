"""Findings contract (`submit_findings` input) and the deterministic evidence validator.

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
# A number in prose, optionally followed by its unit ("143 MB", "256Mi", "12.5%"). Not part of a word, a
# version ("v2.0.0", "2.0.0") or a path.
_TEXT_NUMBER = re.compile(
    r"(?<![\w.:/-])(-?\d+(?:\.\d+)?)(?!\.?\d)\s?(%|[KMGkmg]i?B?\b|bytes\b|ms\b|us\b|millicores\b)?"
)
# Times, dates and window durations describe when or over what span, not measurements: not checked.
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ][\d:.]+Z?)?|\b\d{1,2}:\d{2}(?::\d{2})?(?:\s?(?:UTC|Z))?")
_DURATION = re.compile(
    r"(?<![\w.])\d+(?:\.\d+)?\s?(?:s|sec|secs|seconds?|min|mins|minutes?|h|hrs?|hours?|d|days?|w|weeks?)\b"
)
# "135 to 143 MB", "135-143 MB": the first number of a range takes the unit written after the second.
_RANGE_JOIN = re.compile(r"\s*(?:to|-|–|and)\s*")
_TEXT_UNITS = {"k": "kb", "m": "m", "g": "gb", "kb": "kb", "mb": "mb", "gb": "gb", "ki": "kib", "mi": "mib",
               "gi": "gib", "kib": "kib", "mib": "mib", "gib": "gib", "bytes": "", "%": "%", "ms": "ms", "us": "us",
               "millicores": "millicores"}  # fmt: skip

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
    """A number the agent states; it must match a number in cited evidence (or the brief) within tolerance."""

    name: str
    value: float
    unit: str = ""


class Finding(BaseModel):
    """One claim with its severity, the numbers it states and the evidence ids that back it."""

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


def _text_numbers(text: str, exempt_max_int: int) -> list[tuple[float, str]]:
    """(value, unit) for every measurement-like number in prose; small counts, times and durations skipped."""
    text = _DURATION.sub(" ", _TIMESTAMP.sub(" ", text))
    matches = list(_TEXT_NUMBER.finditer(text))
    out = []
    for i, m in enumerate(matches):
        v = float(m.group(1))
        unit = m.group(2) or ""
        nxt = matches[i + 1] if i + 1 < len(matches) else None
        if (
            not unit
            and nxt is not None
            and nxt.group(2)
            and _RANGE_JOIN.fullmatch(text[m.end() : nxt.start()])
        ):
            unit = nxt.group(2)
        if v.is_integer() and abs(v) <= exempt_max_int:
            continue
        out.append((v, _TEXT_UNITS.get(unit.lower(), "")))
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
    citable = {i: ev for i, ev in evidence.items() if ev.citable}
    all_numbers = brief_numbers + [n for ev in citable.values() for n in ev.numbers]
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
        backing = brief_numbers + [n for ev in evs if ev.citable for n in ev.numbers]
        for n in f.numbers:  # the brief's facts are citable as they are (prompt: "you may cite them")
            if not _matches(n.value, backing, n.unit, tolerance):
                reasons.append(f"number {n.name}={n.value}{n.unit} not in referenced evidence")
        for v, unit in _text_numbers(f.claim, exempt_max_int):
            declared = [n.value for n in f.numbers]
            if not (_matches(v, backing, unit, tolerance) or _matches(v, declared, "", tolerance)):
                reasons.append(f"number {v:g} in claim not backed by evidence")
        for u in _URL.findall(f.claim):
            if u not in known_links:
                reasons.append(f"url {u} not from a tool result")
        if reasons:
            dropped.append(Dropped(item=f"finding: {f.claim[:120]}", reasons=reasons))
        else:
            kept.append(f)
    validated = [n.value for f in kept for n in f.numbers]  # already checked with their units
    changes = []
    for c in submitted.suspected_changes:
        if c.url in known_links:
            changes.append(c)
        else:
            dropped.append(Dropped(item=f"suspected change {c.url}", reasons=["url not from a tool result"]))
    steps = []
    for s in submitted.next_steps:
        bad = [u for u in _URL.findall(s) if u not in known_links]
        bad_n = [
            v for v, u in _text_numbers(s, exempt_max_int)
            if not (_matches(v, all_numbers, u, tolerance) or _matches(v, validated, "", tolerance))
        ]  # fmt: skip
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
        v
        for v, u in _text_numbers(summary, exempt_max_int)
        if not (_matches(v, all_numbers, u, tolerance) or _matches(v, validated, "", tolerance))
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


# A human's question, earlier findings and feedback are context: the agent must re-check them with tools.
# What the detector measured and linked. Everything else in a brief is not evidence: ids (random UUIDs whose
# digit runs would otherwise "back" arbitrary numbers), prompt version, task text, playbook list, and the
# human-written follow_up / feedback context.
CITABLE_BRIEF_KEYS = ("summary", "facts", "links")
# Inside those, identifiers still look like numbers: alert labels (pod names with template hashes),
# fingerprints, image tags. Such keys are skipped, and id-like words dropped from text.
ID_KEYS = frozenset({"labels", "alertmanager_fingerprint", "fingerprint", "image", "old_image", "new_image", "pod",
                     "pods"})  # fmt: skip
ID_SEPARATORS = "-:/@"


def _is_id_word(word: str) -> bool:
    """`podinfo-7997ccfcdc-q6c7k`, `v4.3.0-82de960`, `demo/podinfo:v2`: letters and digits joined by a separator.
    Plain measurements (`256Mi`, `-12%`, `98.9`) have no separator between letters and digits."""
    return (
        any(c in word for c in ID_SEPARATORS)
        and any(c.isalpha() for c in word)
        and any(c.isdigit() for c in word)
    )


def _without_ids(obj: object) -> object:
    if isinstance(obj, dict):
        return {k: _without_ids(v) for k, v in obj.items() if k not in ID_KEYS}
    if isinstance(obj, list | tuple):
        return [_without_ids(v) for v in obj]
    if isinstance(obj, str):
        return " ".join(w for w in obj.split() if not _is_id_word(w))
    return obj


def brief_backing(brief: dict[str, object]) -> tuple[list[float], list[str]]:
    """Numbers and links the brief's detector facts contain (citable without a tool call)."""
    citable = {k: brief[k] for k in CITABLE_BRIEF_KEYS if k in brief}
    return numbers_in(_without_ids(citable)), links_in(citable)
