# Playbook library

Stand-in for the separate `deploy-impact-playbooks` repository (plan 2.8, decision 0035) until that repository
exists. Layout: `global/{name}/`, `clusters/{cluster}/{name}/`, `apps/{cluster}/{namespace}/{app}/{name}/`.
The narrowest scope wins on name clashes (app → cluster → global).

Each playbook has `playbook.yaml` (name, description, inputs, outputs, scope, tags, version, author,
approved_by), `run.py` (only the sandbox SDK; it defines `run(sdk, inputs) -> dict`) and `test_run.py`
(runs `run` against a fake SDK). `approved_by: pending-human-review` means a human has not reviewed it yet.
The investigator lists these playbooks and can run them, but it cannot change them; `propose_playbook` only
writes a proposal.
