# `demo-src` branch: the demo app's source

This is the source repository of the **demo service** that deploy-impact watches on the kind cluster. It
is [podinfo](https://github.com/stefanprodan/podinfo) 6.9.2 plus a small entrypoint that can switch on
two faults, so every detection path can be shown on demand:

| Fault | What it does | How it is switched on |
|---|---|---|
| memory leak | an `awk` loop that grows by 1 MiB every 3 s (anonymous memory, counted in the working set) | baked into a release (`LEAK=on`), or at runtime with `/flags/leak` |
| CPU burn | about 30 % of one core (spin 0.3 s, sleep 0.7 s) | baked in (`CPU_BURN=on`), or at runtime with `/flags/cpu` |

Runtime flags (from 3.1.0 on) are read every 10 s from `/flags`, the `podinfo-flags` ConfigMap, which
`dev/flags.sh leak|cpu on|off` manages on the code branch. A flag flip is **not a deploy**: this is how
the continuous scan is shown catching a problem that no deploy review can see.

## One commit = one release

Each commit is a release, `release <version>: <ticket> <what changed>`. The image tag is
`v<version>-<short sha>`, so deploy-impact can map an image back to its commit and show the commit range
of a deploy.

| Version | Ticket | Change | Fault | What it demonstrates |
|---|---|---|---|---|
| 1.0.0 | DEMO-1 | initial service | none | baseline |
| 1.0.1 | DEMO-2 | new build, same code | none | no-op deploy → `no_significant_change` (and the young-pod memory bias) |
| 2.0.0 | DEMO-3 | response cache | **leak** | deploy review → memory `regression`, later OOMs |
| 2.1.0 | DEMO-4 | payload checksum | **CPU** | deploy review → CPU per request `regression` |
| 3.0.0 | DEMO-5 | fix cache eviction | none | improvement vs 2.x |
| 3.1.0 | DEMO-6 | runtime feature flags | none (flags) | leak without a deploy → scan flag → investigation |
| 4.0.0–4.3.0 | DEMO-7…10 | a deploy train, minutes apart; leak enters in 4.2.0 | **leak** from 4.2.0 | superseded reviews → one batch review |

## How it is built and deployed (from the code branch)

```
dev/build-demo-images.sh     creates the release commits here (idempotent), builds demo/podinfo:v<ver>-<sha>
                             from `git archive` of each commit, loads the images into kind
dev/deploy-version.sh 2.0.0  points the gitops branch at that image → Argo CD deploys it
```

The Dockerfile and entrypoint here are written by `dev/build-demo-images.sh`. Change them there, not here,
or the next build will not match.
