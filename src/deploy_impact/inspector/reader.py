"""The inspector's fixed commands, as pure functions over a host root directory (testable on a fake tree)."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

DEFAULT_TOP_N = 15
MAX_TOP_N = 50
DEFAULT_LOG_LINES = 200
MAX_LOG_LINES = 1000
TAIL_SCAN_BYTES = 4 * 1024 * 1024  # log tail and grep look at this much of the file's end
_POD_UID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_KIB = 1024


class InspectError(ValueError):
    """Unknown command or bad argument (message goes back to the agent)."""


class HostReader:
    """Reads one node's state from read-only mounts rooted at `root` (default `/host`)."""

    def __init__(self, root: str | Path = "/host"):
        self.root = Path(root)

    def _read(self, rel: str) -> str:
        return (self.root / rel).read_text(errors="replace")

    def meminfo(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for line in self._read("proc/meminfo").splitlines():
            k, _, v = line.partition(":")
            parts = v.split()
            if parts:
                out[k.strip() + ("_bytes" if len(parts) > 1 and parts[1] == "kB" else "")] = int(parts[0]) * (
                    _KIB if len(parts) > 1 and parts[1] == "kB" else 1
                )
        return out

    def cpuinfo(self) -> dict[str, Any]:
        text = self._read("proc/cpuinfo")
        models = re.findall(r"^model name\s*:\s*(.+)$", text, re.M)
        return {
            "cpus": len(re.findall(r"^processor\s*:", text, re.M)),
            "model": models[0] if models else None,
        }

    def loadavg(self) -> dict[str, Any]:
        f = self._read("proc/loadavg").split()
        running, total = f[3].split("/")
        return {"load1": float(f[0]), "load5": float(f[1]), "load15": float(f[2]),
                "running": int(running), "tasks": int(total)}  # fmt: skip

    def uptime(self) -> dict[str, Any]:
        up, idle = self._read("proc/uptime").split()[:2]
        return {"uptime_s": float(up), "idle_s": float(idle)}

    def df(self) -> dict[str, Any]:
        """Mounted filesystems of the host (from mountinfo) and usage of what this pod can stat."""
        mounts = []
        for line in self._read("proc/1/mounts").splitlines():
            dev, mnt, fstype = line.split()[:3]
            if fstype in {"proc", "sysfs", "cgroup", "cgroup2", "devpts", "mqueue", "debugfs", "tracefs"}:
                continue
            mounts.append({"device": dev, "mount": mnt, "fstype": fstype})
        usage = []
        for rel in ("var/log",):
            p = self.root / rel
            if p.exists():
                st = os.statvfs(p)
                usage.append({"path": f"/{rel}", "size_bytes": st.f_blocks * st.f_frsize,
                              "free_bytes": st.f_bavail * st.f_frsize})  # fmt: skip
        return {"mounts": mounts, "usage": usage}

    def _proc_stat(self, pid: str) -> dict[str, Any] | None:
        try:
            stat = self._read(f"proc/{pid}/stat")
            status = self._read(f"proc/{pid}/status")
        except OSError:
            return None  # process exited between listing and reading
        comm = stat[stat.index("(") + 1 : stat.rindex(")")]
        fields = stat[stat.rindex(")") + 2 :].split()
        rss_kb = int(m.group(1)) if (m := re.search(r"^VmRSS:\s+(\d+)", status, re.M)) else 0
        return {"pid": int(pid), "comm": comm, "state": fields[0],
                "cpu_ticks": int(fields[11]) + int(fields[12]), "rss_bytes": rss_kb * _KIB}  # fmt: skip

    def processes(self, top: int = DEFAULT_TOP_N, by: str = "rss") -> dict[str, Any]:
        if by not in {"rss", "cpu"}:
            raise InspectError("by must be rss or cpu")
        top = max(1, min(top, MAX_TOP_N))
        procs = [
            p for d in (self.root / "proc").iterdir() if d.name.isdigit() and (p := self._proc_stat(d.name))
        ]
        key = "rss_bytes" if by == "rss" else "cpu_ticks"
        procs.sort(key=lambda p: p[key], reverse=True)
        return {"by": by, "count": len(procs), "top": procs[:top]}

    def process(self, pid: str) -> dict[str, Any]:
        if not pid.isdigit():
            raise InspectError("pid must be a number")
        base = self._proc_stat(pid)
        if base is None:
            raise InspectError(f"no process {pid}")
        cmdline = self._read(f"proc/{pid}/cmdline").replace("\x00", " ").strip()
        limits = self._read(f"proc/{pid}/limits").splitlines()
        return {**base, "cmdline": cmdline[:1000], "limits": limits[:20]}

    def _cgroup_dir(self, pod_uid: str) -> Path:
        if not _POD_UID.match(pod_uid):
            raise InspectError("pod uid must be a UUID")
        token = pod_uid.replace("-", "_")
        cg = self.root / "sys/fs/cgroup"
        for d in cg.glob("**/*pod*"):
            if d.is_dir() and (pod_uid in d.name or token in d.name):
                return d
        raise InspectError(f"no cgroup for pod {pod_uid} on this node")

    def cgroup(self, pod_uid: str) -> dict[str, Any]:
        d = self._cgroup_dir(pod_uid)
        out: dict[str, Any] = {"path": str(d.relative_to(self.root))}
        for name in ("memory.current", "memory.max", "memory.peak", "cpu.max"):
            p = d / name
            if p.exists():
                out[name] = p.read_text().strip()
        for name in ("memory.stat", "cpu.stat", "memory.events"):
            p = d / name
            if p.exists():
                out[name] = {k: int(v) for k, v in (ln.split() for ln in p.read_text().splitlines() if ln)}
        for name in ("memory.pressure", "cpu.pressure", "io.pressure"):
            p = d / name
            if p.exists():
                out[name] = _psi(p.read_text())
        return out

    def pressure(self) -> dict[str, Any]:
        return {r: _psi(self._read(f"proc/pressure/{r}")) for r in ("cpu", "memory", "io")
                if (self.root / f"proc/pressure/{r}").exists()}  # fmt: skip

    def net_stats(self) -> dict[str, Any]:
        ifaces = {}
        for line in self._read("proc/net/dev").splitlines()[2:]:
            name, _, rest = line.partition(":")
            f = [int(x) for x in rest.split()]
            ifaces[name.strip()] = {"rx_bytes": f[0], "rx_errs": f[2], "rx_drop": f[3],
                                    "tx_bytes": f[8], "tx_errs": f[10], "tx_drop": f[11]}  # fmt: skip
        return {"interfaces": ifaces}

    def _tail(self, candidates: list[str], lines: int, grep: str | None) -> dict[str, Any]:
        lines = max(1, min(lines, MAX_LOG_LINES))
        for rel in candidates:
            p = self.root / rel
            if p.is_file():
                with p.open("rb") as f:  # only the end of a large log is read, never the whole file
                    size = f.seek(0, 2)
                    f.seek(max(0, size - TAIL_SCAN_BYTES))
                    text = f.read().decode(errors="replace").splitlines()
                if size > TAIL_SCAN_BYTES:
                    text = text[1:]  # the first line is probably cut
                if grep:
                    text = [ln for ln in text if grep in ln]
                return {"file": f"/{rel}", "lines": text[-lines:]}
        return {
            "file": None,
            "lines": [],
            "note": f"none of {candidates} exists on this node (journald only?)",
        }

    def kernel_log(self, lines: int = DEFAULT_LOG_LINES) -> dict[str, Any]:
        return self._tail(["var/log/kern.log", "var/log/messages", "var/log/syslog"], lines, None)

    def kubelet_log(self, lines: int = DEFAULT_LOG_LINES, grep: str | None = None) -> dict[str, Any]:
        return self._tail(["var/log/kubelet.log", "var/log/syslog", "var/log/messages"], lines, grep)

    def os_release(self) -> dict[str, Any]:
        out = {}
        for line in self._read("etc/os-release").splitlines():
            k, _, v = line.partition("=")
            if k:
                out[k] = v.strip('"')
        return out

    def commands(self) -> dict[str, Callable[..., dict[str, Any]]]:
        return {
            "meminfo": self.meminfo, "cpuinfo": self.cpuinfo, "loadavg": self.loadavg, "uptime": self.uptime,
            "df": self.df, "processes": self.processes, "process": self.process, "cgroup": self.cgroup,
            "pressure": self.pressure, "net_stats": self.net_stats, "kernel_log": self.kernel_log,
            "kubelet_log": self.kubelet_log, "os_release": self.os_release,
        }  # fmt: skip

    def run(self, command: str, args: dict[str, str]) -> dict[str, Any]:
        """Dispatch one allowlisted command. `args` come from the query string (strings)."""
        fn = self.commands().get(command)
        if fn is None:
            raise InspectError(f"unknown command {command!r}; allowed: {sorted(self.commands())}")
        kw: dict[str, Any] = {}
        for k, v in args.items():
            if k in {"top", "lines"}:
                if not v.isdigit():
                    raise InspectError(f"{k} must be a number")
                kw[k] = int(v)
            elif k in {"by", "pid", "pod_uid", "grep"}:
                kw[k] = v
            else:
                raise InspectError(f"unknown argument {k}")
        try:
            return fn(**kw)
        except TypeError as e:
            raise InspectError(f"bad arguments for {command}: {e}") from e
        except FileNotFoundError as e:
            raise InspectError(f"{command}: not available on this node ({e.filename})") from e


def _psi(text: str) -> dict[str, dict[str, float]]:
    out = {}
    for line in text.splitlines():
        kind, *pairs = line.split()
        out[kind] = {k: float(v) for k, v in (p.split("=") for p in pairs)}
    return out
