"""Node inspector (plan 2.16 layer 2): a DaemonSet that answers a fixed set of read-only questions about its
node by reading host files under read-only mounts (`/host/proc`, `/host/sys`, `/host/var/log`,
`/host/etc/os-release`). It never runs host binaries and has no free-form command."""
