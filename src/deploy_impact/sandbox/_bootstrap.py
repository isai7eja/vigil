"""Child-side entry of a sandbox run: install the guard, then run the script.

`python -I -m deploy_impact.sandbox._bootstrap <script.py>`. The guard is a `sys.addaudithook` hook (it cannot
be removed once installed) that refuses: process creation, signals, ctypes library loading, reads outside the
interpreter, our packages, the run's temp dir and a few system files (CA bundle, resolver, zoneinfo, fonts),
writes and deletes outside the temp dir, opening directories (which would enable `dir_fd=` escapes), binding
or datagram sends, and connections to endpoints (ip, port) outside the allowlist. The agent kubeconfig is
read into the SDK's client before the guard is installed and is unreadable afterwards.

It is defence in depth. The hard limits are the read-only agent identity, the container's read-only root
filesystem and the NetworkPolicy (plan 2.11 / 2.16).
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
    "webbrowser.open", "sys.remote_exec", "socket.bind", "os.chdir",
}  # fmt: skip
PATH_EVENTS = {"os.remove", "os.rmdir", "os.rename", "os.mkdir", "os.chmod", "os.chown", "os.symlink",
               "os.link", "os.truncate", "os.utime", "shutil.rmtree", "shutil.move", "shutil.copyfile",
               "os.chflags", "os.lchflags"}  # fmt: skip
SEND_EVENTS = {"socket.sendto", "socket.sendmsg"}
# Modules that would re-provide a stripped or denied capability if (re)loaded after the guard is installed.
DENY_IMPORTS = {"_posixsubprocess", "_xxsubinterpreters", "_xxinterpchannels", "_interpreters"}
SYSTEM_READ = (
    "/etc/ssl", "/etc/pki", "/etc/ca-certificates", "/usr/lib/ssl", "/usr/share/ca-certificates",
    "/etc/hosts", "/etc/resolv.conf", "/etc/nsswitch.conf", "/etc/gai.conf", "/etc/services", "/etc/protocols",
    "/etc/localtime", "/usr/share/zoneinfo", "/private/var/db/timezone",
    "/usr/share/fonts", "/System/Library/Fonts", "/Library/Fonts",
    "/dev/null", "/dev/urandom", "/var/run/secrets/kubernetes.io/serviceaccount",
)  # fmt: skip


class SandboxViolation(PermissionError):
    """A sandboxed script attempted a refused action."""


def _real(p: str) -> str:
    return os.path.realpath(p)


def read_roots(tmp: str, package_dirs: list[str]) -> list[str]:
    """Paths a script may read: the run temp dir, the interpreter, our packages and a few system files."""
    prefixes = {sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix}
    return sorted({_real(p) for p in (tmp, *prefixes, *package_dirs, *SYSTEM_READ)})


def _under(path: str, roots: list[str]) -> bool:
    return any(path == r or path.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


def _refuse(*_: Any, **__: Any) -> Any:
    raise SandboxViolation("sandbox: process creation (fork_exec) is not allowed")


def _strip_process_creation() -> None:
    """`_posixsubprocess.fork_exec` raises no audit event; replace every reference before the script runs."""
    import _posixsubprocess
    import subprocess  # noqa: F401  # imported now so later imports reuse it (with the stub)

    original = _posixsubprocess.fork_exec
    for mod in list(sys.modules.values()):
        for name, value in list(vars(mod).items()) if mod is not None else []:
            if value is original:
                setattr(mod, name, _refuse)


def install(endpoints: list[tuple[str, int]], tmp: str, package_dirs: list[str]) -> None:
    """Install the audit hook. `endpoints` are the (host, port) pairs the SDK may connect to."""
    tmp_real = _real(tmp)
    roots = read_roots(tmp, package_dirs)
    allowed: set[tuple[str, int]] = set()
    hosts: set[str] = set()
    for host, port in endpoints:
        hosts.add(host.lower())
        try:
            allowed |= {(str(ai[4][0]), port) for ai in socket.getaddrinfo(host, port)}
        except OSError:
            continue  # an allowlisted host that does not resolve simply cannot be reached
    ips = {ip for ip, _ in allowed}
    _strip_process_creation()

    def resolve(path: Any) -> str:
        return _real(os.fsdecode(path))

    def check_addr(event: str, addr: Any) -> None:
        if not isinstance(addr, tuple):
            raise SandboxViolation(f"sandbox: {event} to a non-IP address (unix socket) is not allowed")
        ip, port = str(addr[0]), int(addr[1])
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            raise SandboxViolation(f"sandbox: {event} to {ip} is not allowed") from None
        if (ip, port) not in allowed:
            raise SandboxViolation(f"sandbox: {event} to {ip}:{port} is not in the network allowlist")

    def hook(event: str, args: tuple[Any, ...]) -> None:
        if event in DENY_EVENTS:
            raise SandboxViolation(f"sandbox: {event} is not allowed")
        if event == "open":
            path, mode, flags = args
            if path is None or isinstance(path, int):
                return  # fd-based: the fd was opened (and checked) earlier
            real = resolve(path)
            writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (flags or 0) & WRITE_FLAGS
            if writing and not _under(real, [tmp_real]):
                raise SandboxViolation(f"sandbox: writing {path!r} is not allowed (only the temp dir)")
            if not _under(real, roots):
                raise SandboxViolation(f"sandbox: reading {path!r} is not allowed")
            if os.path.isdir(real):
                raise SandboxViolation(f"sandbox: opening directory {path!r} is not allowed")
        elif event == "import" and args[0] in DENY_IMPORTS:
            raise SandboxViolation(f"sandbox: importing {args[0]} is not allowed")
        elif event in PATH_EVENTS:
            for a in args[:2]:
                if isinstance(a, str | bytes | os.PathLike) and not _under(resolve(a), [tmp_real]):
                    raise SandboxViolation(f"sandbox: {event} on {os.fsdecode(a)} is not allowed")
        elif event == "socket.getaddrinfo":
            host = args[0]
            if host is not None and os.fsdecode(host).lower() not in hosts and os.fsdecode(host) not in ips:
                raise SandboxViolation(f"sandbox: host {os.fsdecode(host)} is not in the network allowlist")
        elif event == "socket.connect":
            check_addr(event, args[1])
        elif event in SEND_EVENTS:
            raise SandboxViolation(f"sandbox: {event} (datagrams) is not allowed")

    sys.addaudithook(hook)


def main() -> None:
    """Preload what needs secrets or process creation, install the guard, run the script."""
    cfg = json.loads(os.environ["DEPLOY_IMPACT_SDK"])
    import deploy_impact
    import deploy_impact_sdk

    deploy_impact_sdk.preload()
    package_dirs = [os.path.dirname(deploy_impact.__file__), os.path.dirname(deploy_impact_sdk.__file__)]
    endpoints = [(str(h), int(p)) for h, p in cfg.get("endpoints", [])]
    install(endpoints, cfg["tmp"], package_dirs)
    script = sys.argv[1]
    sys.argv = [script]
    runpy.run_path(script, run_name="__main__")


if __name__ == "__main__":
    main()
