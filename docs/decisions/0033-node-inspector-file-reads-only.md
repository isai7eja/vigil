# 0033. Node inspector reads files only; df and kubelet logs are limited

Status: accepted (made autonomously, 2026-12-31)

## Decision
The inspector answers the 13 fixed commands of plan 2.16 from `/host/proc`, `/host/sys`, `/host/var/log` and
`/host/etc/os-release`, all mounted read-only. There is no host root mount, so `df` lists the host's mounts
(from `/proc/1/mounts`) and statvfs only works for `/var/log`. kind nodes log the kubelet to journald, so
`kubelet_log`/`kernel_log` report "not available" there. The pod has no ServiceAccount token, no hostPID,
hostNetwork or hostIPC, runs non-root with a read-only root filesystem and drops all capabilities. Ingress is
limited by NetworkPolicy to deploy-impact and sandbox pods; it has no egress.
