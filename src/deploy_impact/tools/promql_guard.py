"""Scope and size checks for agent-supplied PromQL (plan 2.11 `promql_query`).

The agent may only read series of its own namespace. Every vector selector in the query must carry an exact
`namespace="<scope namespace>"` matcher. A selector without a namespace matcher is allowed only when the
caller asked for cluster-wide data AND the metric name has one of the configured node-level prefixes
(`node_`, `kube_node_`, ...), so "cluster-wide" can never be used to read another team's containers.

This is a lexer, not a full PromQL parser: it walks the query, skips strings, durations (`[5m]`), grouping
label lists (`by (...)`, `on (...)`) and function calls, and collects every `metric{...}` / `{...}` selector.
Anything it cannot classify is rejected (fail closed).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

KEYWORDS = {
    "by", "without", "on", "ignoring", "group_left", "group_right", "offset", "bool",
    "and", "or", "unless", "atan2", "start", "end",
}  # fmt: skip
GROUPING = {"by", "without", "on", "ignoring", "group_left", "group_right"}
_IDENT = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
_MATCHER = re.compile(
    r'\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*(=~|!~|!=|=)\s*("(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\')\s*,?'
)


class PromQLRejected(ValueError):
    """The query violates the scope or size rules; the message is shown to the agent."""


@dataclass
class Selector:
    metric: str | None
    matchers: list[tuple[str, str, str]] = field(default_factory=list)

    def label(self, name: str) -> list[tuple[str, str]]:
        return [(op, v) for n, op, v in self.matchers if n == name]


def _skip_string(q: str, i: int) -> int:
    quote = q[i]
    i += 1
    while i < len(q):
        if q[i] == "\\":
            i += 2
            continue
        if q[i] == quote:
            return i + 1
        i += 1
    raise PromQLRejected("unterminated string literal")


def _skip_parens(q: str, i: int) -> int:
    """i points at '('; returns the index after the matching ')'."""
    depth = 0
    while i < len(q):
        c = q[i]
        if c in "\"'`":
            i = _skip_string(q, i)
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise PromQLRejected("unbalanced parentheses")


def _parse_matchers(body: str) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    pos = 0
    body = body.strip()
    while pos < len(body):
        m = _MATCHER.match(body, pos)
        if not m:
            raise PromQLRejected(f"cannot parse label matchers {{{body}}}")
        raw = m.group(3)[1:-1]
        out.append((m.group(1), m.group(2), re.sub(r"\\(.)", r"\1", raw)))
        pos = m.end()
    return out


def selectors(q: str) -> list[Selector]:
    """All vector selectors in `q`, in order."""
    out: list[Selector] = []
    i, n = 0, len(q)
    while i < n:
        c = q[i]
        if c.isspace():
            i += 1
        elif c in "\"'`":
            i = _skip_string(q, i)
        elif c == "[":
            j = q.find("]", i)
            if j < 0:
                raise PromQLRejected("unbalanced brackets")
            i = j + 1
        elif c == "{":
            j = q.find("}", i)
            if j < 0:
                raise PromQLRejected("unbalanced braces")
            out.append(Selector(None, _parse_matchers(q[i + 1 : j])))
            i = j + 1
        elif c.isdigit() or (c == "." and i + 1 < n and q[i + 1].isdigit()):
            m = re.compile(r"[0-9.eExXa-fA-F]+[smhdwy]*").match(q, i)
            i = m.end() if m else i + 1
        elif _IDENT.match(q, i):
            m = _IDENT.match(q, i)
            assert m is not None  # matched in the elif condition
            word, i = m.group(0), m.end()
            k = i
            while k < n and q[k].isspace():
                k += 1
            if word.lower() in GROUPING:
                i = _skip_parens(q, k) if k < n and q[k] == "(" else i
            elif word.lower() in KEYWORDS:
                continue
            elif k < n and q[k] == "(":
                continue  # function or aggregation call; its arguments are scanned normally
            elif (nxt := _IDENT.match(q, k)) and nxt.group(0).lower() in ("by", "without"):
                continue  # aggregation written as `sum by (...) (...)`
            elif k < n and q[k] == "{":
                j = q.find("}", k)
                if j < 0:
                    raise PromQLRejected("unbalanced braces")
                out.append(Selector(word, _parse_matchers(q[k + 1 : j])))
                i = j + 1
            else:
                out.append(Selector(word))
        else:
            i += 1
    return out


def check_scope(
    q: str, namespace: str | None, cluster_wide: bool, cluster_wide_prefixes: list[str]
) -> list[Selector]:
    """Raise PromQLRejected unless every selector stays inside `namespace` (see module docstring).

    Args:
        namespace: the run's namespace; None for a cluster-wide run (then only node-level metrics are allowed).
        cluster_wide: the agent asked for cluster-wide data (node metrics).
        cluster_wide_prefixes: metric-name prefixes allowed without a namespace matcher.
    """
    sels = selectors(q)
    if not sels:
        raise PromQLRejected("query has no series selector")
    for s in sels:
        if s.metric is None and not s.matchers:
            raise PromQLRejected("empty selector {}")
        ns = s.label("namespace")
        name = s.metric or next((v for n, op, v in s.matchers if n == "__name__" and op == "="), None)
        if ns:
            bad = [(op, v) for op, v in ns if op != "=" or v != namespace]
            if bad or namespace is None:
                raise PromQLRejected(
                    f'selector {name or "{}"} must use namespace="{namespace}" exactly (found {ns})'
                )
            continue
        if cluster_wide and name and any(name.startswith(p) for p in cluster_wide_prefixes):
            continue
        hint = (
            f"node-level metrics need cluster_wide=true and a name starting with {cluster_wide_prefixes}"
            if cluster_wide or namespace is None
            else f'add namespace="{namespace}"'
        )
        raise PromQLRejected(f"selector {name or '{}'} has no namespace matcher; {hint}")
    return sels


def check_range(
    start: datetime, end: datetime, step_s: int, retention_s: int | None, max_points: int
) -> None:
    """Range caps: end after start, inside retention, at most `max_points` points per series."""
    if end <= start:
        raise PromQLRejected("end must be after start")
    if step_s <= 0:
        raise PromQLRejected("step must be positive")
    span = (end - start).total_seconds()
    if retention_s is not None and span > retention_s:
        raise PromQLRejected(f"range {int(span)}s exceeds Prometheus retention {retention_s}s")
    points = int(span // step_s) + 1
    if points > max_points:
        raise PromQLRejected(f"{points} points per series exceeds the cap {max_points}; use a larger step")
