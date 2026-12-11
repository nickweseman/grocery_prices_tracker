"""Let `arbiter serve` replace an earlier Arbiter web app that still holds the port.

Starting the web app again (from Task Scheduler, or by hand) should give the new code, not fail
with "address already in use" while the old server keeps serving old pages. On start, if the port
is held by another `arbiter serve`, that process is stopped and the new one takes the port. Any
other program on the port is left alone and reported.

Only the process listening on the port is stopped, not its children: a price check started from
the web app runs in its own process and carries on.
"""
from __future__ import annotations

import os
import re
import socket
import subprocess
import time

NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
LOCAL_ADDRS = {"127.0.0.1", "0.0.0.0", "[::1]", "[::]"}
SERVE_RE = re.compile(r"arbiter(?:\.cli|\.exe|\b)\S*\s.*\bserve\b", re.IGNORECASE)


class PortInUse(Exception):
    pass


def _run(args: list[str]) -> str:
    return subprocess.run(args, capture_output=True, text=True, creationflags=NO_WINDOW,
                          timeout=30).stdout or ""


def parse_netstat(text: str, port: int) -> int | None:
    """The PID listening on a local TCP port, from `netstat -ano -p TCP` output."""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 5 or parts[0].upper() != "TCP" or parts[3].upper() != "LISTENING":
            continue
        addr, _, p = parts[1].rpartition(":")
        if p == str(port) and addr in LOCAL_ADDRS:
            return int(parts[4])
    return None


def port_owner(port: int) -> int | None:
    return parse_netstat(_run(["netstat", "-ano", "-p", "TCP"]), port)


def command_line(pid: int) -> str:
    return _run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"]).strip()


def is_arbiter_serve(cmd: str) -> bool:
    return bool(SERVE_RE.search(cmd or ""))


def port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def take_over_port(host: str, port: int, wait: float = 15.0, owner=port_owner, cmdline=command_line,
                   kill=None, free=None) -> str | None:
    """Stop an earlier `arbiter serve` holding the port. Returns a note of what was stopped, or
    None when the port was free. Raises PortInUse when another program holds it."""
    free = free or (lambda: port_free(host, port))
    kill = kill or (lambda pid: _run(["taskkill", "/PID", str(pid), "/F"]))
    if free():
        return None
    pid = owner(port)
    if pid is None:
        raise PortInUse(f"port {port} is in use, and the program using it could not be found")
    if pid == os.getpid():
        return None
    cmd = cmdline(pid)
    if not is_arbiter_serve(cmd):
        raise PortInUse(f"port {port} is in use by another program (process {pid}: {cmd or 'unknown'}); "
                        "set web.port in config.yaml to another port, or close that program")
    kill(pid)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if free():
            return f"Stopped the earlier Arbiter web app (process {pid}) that was using port {port}"
        time.sleep(0.25)
    raise PortInUse(f"stopped the earlier Arbiter web app (process {pid}), but port {port} is still in use")
