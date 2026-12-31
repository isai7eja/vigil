"""Child-side entry of a sandbox run: install the guard, then run the script.

`python -I -m deploy_impact.sandbox._bootstrap <script.py>`. The guard is a `sys.addaudithook` hook (it cannot
be removed once installed) that refuses: process creation, signals, ctypes library loading, writes and
deletes outside the run's temp dir, and network connections to hosts outside the allowlist. It is defence in
depth. The hard limits are the read-only agent identity, the container's read-only root filesystem and the
NetworkPolicy (plan 2.11 / 2.16).
"""

from __future__ import annotations

import ipaddress
import json
import os
import runpy
import socket
import sys
from typing import Any

WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
DENY_EVENTS = {
    "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.forkpty",
    "os.kill", "os.killpg", "ctypes.dlopen", "ctypes.dlsym", "ctypes.cdata", "pty.spawn", "os.startfile",
    "webbrowser.open", "sys.remote_exec",
}  # fmt: skip
PATH_EVENTS = {"os.remove", "os.rmdir", "os.rename", "os.mkdir", "os.chmod", "os.chown", "os.symlink",
               "os.link", "os.truncate", "os.utime", "shutil.rmtree", "shutil.move", "shutil.copyfile",
               "os.chflags", "os.lchflags"}  # fmt: skip


class SandboxViolation(PermissionError):
    pass


def install(allowed_hosts: list[str], tmp: str) -> None:
    tmp_real = os.path.realpath(tmp)
    allowed_ips: set[str] = set()
    for h in allowed_hosts:
        try:
            allowed_ips |= {str(ai[4][0]) for ai in socket.getaddrinfo(h, None)}
        except OSError:
            continue  # an allowlisted host that does not resolve simply cannot be reached
    hosts = {h.lower() for h in allowed_hosts}

    def inside_tmp(path: Any) -> bool:
        if isinstance(path, int):
            return True  # fd-based calls operate on files that were already opened (and checked)
        p = os.path.realpath(os.fsdecode(path))
        return p == tmp_real or p.startswith(tmp_real + os.sep)

    def hook(event: str, args: tuple[Any, ...]) -> None:
        if event in DENY_EVENTS:
            raise SandboxViolation(f"sandbox: {event} is not allowed")
        if event == "open":
            path, mode, flags = args
            writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (flags or 0) & WRITE_FLAGS
            if writing and path is not None and not inside_tmp(path):
                raise SandboxViolation(f"sandbox: writing {path!r} is not allowed (only the temp dir)")
        elif event in PATH_EVENTS:
            for a in args[:2]:
                if isinstance(a, str | bytes | os.PathLike) and not inside_tmp(a):
                    raise SandboxViolation(f"sandbox: {event} on {os.fsdecode(a)} is not allowed")
        elif event == "socket.getaddrinfo":
            host = args[0]
            if (
                host is not None
                and os.fsdecode(host).lower() not in hosts
                and os.fsdecode(host) not in allowed_ips
            ):
                raise SandboxViolation(f"sandbox: host {os.fsdecode(host)} is not in the network allowlist")
        elif event == "socket.connect":
            addr = args[1]
            if isinstance(addr, tuple):
                ip = str(addr[0])
                try:
                    ipaddress.ip_address(ip)
                except ValueError:
                    raise SandboxViolation(f"sandbox: connect to {ip} is not allowed") from None
                if ip not in allowed_ips:
                    raise SandboxViolation(f"sandbox: connect to {ip} is not in the network allowlist")
            else:
                raise SandboxViolation("sandbox: unix sockets are not allowed")

    sys.addaudithook(hook)


def main() -> None:
    cfg = json.loads(os.environ["DEPLOY_IMPACT_SDK"])
    install(cfg.get("allowed_hosts", []), cfg["tmp"])
    script = sys.argv[1]
    sys.argv = [script]
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main()
