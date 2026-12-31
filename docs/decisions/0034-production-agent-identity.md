# 0034. Production: how the agent's tools get the agent identity

Status: accepted (option B implemented); option C recorded for your inspection: **please review**

## Context
A pod has exactly one ServiceAccount, and any process in it that talks to the API server uses it by default.
The service runs as `deploy-impact` (cluster-wide read). Every agent tool (structured k8s reads, kubectl,
sandbox scripts) must run as `deploy-impact-agent` (read-only, no secrets/exec/proxy/token). The plan placed
the tool server "in the service", i.e. inside a pod whose identity is `deploy-impact`.

## Options

**A. Second credential in the service's worker container (the original proposal). Rejected.**
A long-lived `service-account-token` Secret, or a TokenRequest sidecar (which needs `deploy-impact` to be
allowed to create tokens for the agent), turned into a kubeconfig that only the tools use. Two identities in one
container: the separation depends on every code path picking the right kubeconfig. A tool that falls back to
the default client silently runs as the service, which is exactly what this layer must rule out.

**B. The whole investigation worker runs as the agent (implemented).**
New Deployment `deploy-impact-investigator` with `serviceAccountName: deploy-impact-agent`. It contains the job
loop, the runner, the per-run stdio tool server and the sandbox subprocesses.
- `automountServiceAccountToken: false`, then an explicit projected token: 1h, rotated by the kubelet. No Secret.
- The pod has no other identity, so a fallback to the default client *is* the agent identity.
- Self-check at start (`deploy-impact investigate --selfcheck` is also a one-shot command).
- It claims nothing while its runner cannot run in the cluster (no `claude` CLI in the image, no API key for
  the SDK runner yet). Queued jobs wait; they do not fail.
- NetworkPolicy: no ingress. Egress only to DNS, Postgres, the node inspector, Prometheus, and ports 443/6443
  (API server, GitHub, model API). The node inspector admits the investigator pod.
- The service's pods keep running as `deploy-impact` and never claim investigations.
- Each run still starts its own tool server over stdio, bound by its run file to one job, run and scope.
  Scope pinning stays structural (one process per run), with no request-level auth to get right.

**C. Separate tools Deployment, MCP over HTTP (reviewer's proposal; not implemented).**
`deploy-impact-tools` as `deploy-impact-agent` (sandbox under the same account). The worker stays in the
service pod and connects to it over MCP HTTP. A NetworkPolicy admits only worker pods, plus a shared bearer
token. The tool server returns evidence payloads and the worker writes them to the artifact store.

## B vs C
| | B (implemented) | C |
|---|---|---|
| Tool code can fall back to the service identity | no | no |
| Model API key in the same pod as agent tools | yes (when it exists) | no (stays in the service pod) |
| DB URL in the same pod as agent tools | yes (the tools read events from it) | yes, unless the worker proxies those reads too |
| Per-run scope binding | structural: one stdio process per run | per request: each call must carry an authenticated run id/scope |
| New parts | none (same stdio MCP config, in-cluster variant `config/agent-mcp.incluster.json`) | HTTP transport, bearer token, evidence hand-back protocol |

C's real advantage is isolating the model API key from tool and sandbox code by a pod boundary. In B that
isolation is by code: the sandbox gets a minimal environment, and the tool server gets only its run file. If
that is not enough, move from B to C. Nothing else in B has to change: the tool server is the same code, and
only its transport and its persistence path change.

## Artifact store
Both B and C add a second Deployment that writes artifacts. ReadWriteOnce means one *node*, not one pod, so on
kind (one worker) the shared PVC works. On a multi-node cluster neither design (nor the service's own two
replicas) can share an RWO volume. Production needs the object-store ArtifactStore (decision 0014) in both cases.

## Not done
- No runner in the cluster yet. The image has no `claude` CLI or `kubectl`; the kubectl tool returns "not
  installed" instead of crashing. The SDK runner needs an API key from a Secret.
- Whether kind's CNI enforces NetworkPolicy has not been verified; the policies are tested as manifests.
