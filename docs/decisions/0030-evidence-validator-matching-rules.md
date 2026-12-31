# 0030. Evidence validator: how a number "matches" evidence

Status: accepted (made autonomously, 2026-12-31): **please review**

## Context
Plan 2.9: every number in a finding must match a value in the cited evidence "with tolerance for rounding".
Agents state memory in MiB while Prometheus returns bytes, and percentages while ratios are 0–1.

## Decision
- Tolerance: relative 1% (`investigations.number_tolerance`).
- Unit scaling: only the scale the agent **declares** in `numbers[].unit` (`%`→×100, `MiB`→/2^20, `ms`→×1000,
  `millicores`/`m`→×1000, `KiB/GiB/KB/MB/GB`, `rpm`→×60), plus identity.
- `numbers[]` must match the evidence the finding cites. Numbers written in the claim text must match the cited
  evidence, the brief, or the finding's own (validated) declared numbers. Integers ≤ 10 in prose are exempt
  (counts like "3 pods"; `investigations.text_number_exempt_max_int`).
- Summary and next steps are checked against all of this run's evidence plus validated numbers. An unbacked
  summary is replaced by the first valid claim. Unbacked next steps are dropped.
- URLs (suspected changes, playbook PRs, links in text) must appear in a tool result of this run or in the brief.
- Evidence from other runs of the same job (retries) is ignored.

## Consequences
The agent must copy numbers from tool results, as the prompt tells it. "Grew by 40%" is accepted only if a
PromQL query computed that 40%.
