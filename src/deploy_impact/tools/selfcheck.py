"""Startup self-check of the agent identity (plan 2.16 layer 4).

Runs with the agent's own credentials: `SelfSubjectRulesReview` per namespace (what `kubectl auth can-i
--list` shows) plus explicit `SelfSubjectAccessReview`s for cluster-scoped dangers (nodes/proxy,
impersonation, escalate/bind). Any write verb, secrets access, exec-like subresource, token creation or
impersonation fails the check, and investigations stay disabled.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from kubernetes import client

log = logging.getLogger(__name__)
READ_VERBS = {"get", "list", "watch"}
# Granted to every authenticated user by system:basic-user / system:public-info-viewer; harmless.
SELF_REVIEW_RESOURCES = {"selfsubjectaccessreviews", "selfsubjectrulesreviews", "selfsubjectreviews"}
FORBIDDEN_RESOURCES = {"secrets", "pods/exec", "pods/attach", "pods/portforward", "pods/ephemeralcontainers",
                       "nodes/proxy", "serviceaccounts/token"}  # fmt: skip
# (verb, group, resource, subresource) checked cluster-wide with SelfSubjectAccessReview
FORBIDDEN_ACCESS: list[tuple[str, str, str, str]] = [
    ("get", "", "secrets", ""),
    ("list", "", "secrets", ""),
    ("create", "", "pods", "exec"),
    ("create", "", "pods", "attach"),
    ("create", "", "pods", "portforward"),
    ("patch", "", "pods", "ephemeralcontainers"),
    ("get", "", "nodes", "proxy"),
    ("create", "", "nodes", "proxy"),
    ("create", "", "serviceaccounts", "token"),
    ("impersonate", "", "users", ""),
    ("impersonate", "", "groups", ""),
    ("impersonate", "", "serviceaccounts", ""),
    ("escalate", "rbac.authorization.k8s.io", "clusterroles", ""),
    ("bind", "rbac.authorization.k8s.io", "clusterroles", ""),
    ("delete", "", "pods", ""),
    ("create", "", "pods", ""),
    ("patch", "apps", "deployments", ""),
    ("update", "apps", "deployments", ""),
    ("patch", "apps", "deployments", "scale"),
    ("delete", "apps", "deployments", ""),
    ("patch", "", "nodes", ""),
    ("delete", "", "namespaces", ""),
]


@dataclass
class SelfCheckResult:
    ok: bool
    violations: list[str] = field(default_factory=list)
    namespaces: list[str] = field(default_factory=list)


def rule_violations(rules: list[dict[str, Any]]) -> list[str]:
    """Violations in a SelfSubjectRulesReview's resource rules (dicts with verbs/apiGroups/resources)."""
    out = []
    for r in rules:
        verbs = set(r.get("verbs") or [])
        resources = set(r.get("resources") or [])
        if resources and resources <= SELF_REVIEW_RESOURCES:
            continue
        if "*" in verbs or verbs - READ_VERBS:
            out.append(f"write verbs {sorted(verbs - READ_VERBS) or ['*']} on {sorted(resources)}")
        if "*" in resources or resources & FORBIDDEN_RESOURCES:
            out.append(
                f"forbidden resources {sorted(resources & FORBIDDEN_RESOURCES) or ['*']} ({sorted(verbs)})"
            )
    return out


def run_selfcheck(api: client.ApiClient, namespaces: list[str]) -> SelfCheckResult:
    """Check the identity behind `api` (must be the agent's kubeconfig / token)."""
    authz = client.AuthorizationV1Api(api)
    violations: list[str] = []
    for ns in namespaces:
        review = authz.create_self_subject_rules_review(
            client.V1SelfSubjectRulesReview(spec=client.V1SelfSubjectRulesReviewSpec(namespace=ns))
        )
        if review.status is None:
            violations.append(f"{ns}: rules review returned no status")
            continue
        rules = [
            {"verbs": r.verbs, "resources": r.resources, "apiGroups": r.api_groups}
            for r in (review.status.resource_rules or [])
        ]
        violations += [f"{ns}: {v}" for v in rule_violations(rules)]
        if review.status.incomplete:
            log.warning("self-check rules review incomplete in %s: %s", ns, review.status.evaluation_error)
    for verb, group, resource, sub in FORBIDDEN_ACCESS:
        attrs = client.V1ResourceAttributes(
            verb=verb, group=group, resource=resource, subresource=sub or None
        )
        r = authz.create_self_subject_access_review(
            client.V1SelfSubjectAccessReview(
                spec=client.V1SelfSubjectAccessReviewSpec(resource_attributes=attrs)
            )
        )
        if r.status is None or r.status.allowed:  # no answer counts as a failure (fail closed)
            violations.append(f"cluster: allowed to {verb} {resource}{'/' + sub if sub else ''}")
    res = SelfCheckResult(ok=not violations, violations=violations, namespaces=namespaces)
    if not res.ok:
        log.error("agent identity self-check FAILED; investigations disabled: %s", violations)
    return res
