# 0034. Production: how the in-cluster tool server gets the agent identity

Status: proposed (not implemented): **please review**

## Context
A pod has one ServiceAccount. The service runs as `deploy-impact`. The agent's tools must run as
`deploy-impact-agent` (read-only, plan 2.16 layer 1).

## Proposal
Mount a token for `deploy-impact-agent` (a `kubernetes.io/service-account-token` Secret, or a token refreshed
by a small sidecar via TokenRequest) into the worker container only. Set `investigations.agent_kubeconfig` to a
kubeconfig built from it. The service's own SA keeps no permission on that Secret.
Not needed for kind (decision 0031). Decide before Phase 10.
