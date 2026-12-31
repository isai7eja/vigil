# 0035. Playbook library lives in this repo for now; seeds await human approval

Status: accepted for dev: **please review**

## Context
The plan puts playbooks in a separate `deploy-impact-playbooks` repository, with human review on every change.
No such repository exists yet, and the agent must never merge or publish playbooks itself.

## Decision
- `playbooks/` in this repo stands in for that repository: same layout (`global/`, `clusters/{cluster}/`,
  `apps/{cluster}/{ns}/{app}/`), and the narrowest scope wins. `investigations.playbooks_root` points at it,
  so moving to the real repository is a config change (a checkout or a mounted volume).
- The five seed playbooks are `approved_by: pending-human-review`. They run, but a human should read each one
  (`run.py` and its PromQL) and put their name in `approved_by` before production.
- `propose_playbook` only writes `investigations/{job}/proposals/`. It never opens a PR.
- Playbooks use only the standard library, numpy and the SDK. pandas is not installed (smaller sandbox
  image, fewer import side effects).

## Consequences
Playbook tests run with the main suite (`testpaths` includes `playbooks`). Two seeds were rewritten after
review to scope by Deployment through `deploy_impact:pod_deployment:info` and to use the recorded working set.
