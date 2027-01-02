"""Machine vitals for the dashboard: CPU, memory, disk, and where the memory goes (D55).

loom runs dozens of agent CLIs, their MCP helpers and dev servers on one machine, and what runs
out first is memory — quietly. On 2027-01-01 a 48 GB Mac carried 81 GB of demand: 26 GB in 56
chats (47 of them idle for days) and 24 GB in one leaking Docker Desktop process. Nothing in loom
showed it; it took an afternoon of `top` and `footprint` to find.

macOS only (`supported: False` elsewhere). Every number is the kernel's own, none is estimated:
  • CPU busy %   host_statistics(HOST_CPU_LOAD_INFO): tick deltas between two samples.
  • memory       vm_stat. "used" = app (anonymous − purgeable) + wired + compressor, which is how
                 Activity Monitor counts it; file cache is not "used". Swap from vm.swapusage,
                 pressure from kern.memorystatus_vm_pressure_level.
  • disk         shutil.disk_usage(home).
  • per process  proc_pid_rusage's phys_footprint, the number in Activity Monitor's Memory column.
                 Unlike RSS it counts compressed and swapped pages: an idle chat's RSS is about a
                 third of what closing it gives back.

A process belongs to a chat when walking up its parents reaches that chat's pty_server daemon
(the daemon's socket is named after the chat id): that is the agent and its helpers. What this
loom server spawned besides is dev servers, charged to the chat whose task they serve when the
caller says which process serves which chat. Everything else is grouped by app.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path

SUPPORTED = sys.platform == "darwin"
_TTL = 5.0  # seconds a snapshot is reused: several browser tabs poll, one measurement serves them
_APPS_SHOWN = 8

_PRESSURE = {1: "normal", 2: "warn", 4: "critical"}
_CHAT_SOCKET = re.compile(r"loomx-([0-9A-Za-z_-]+)\.sock")
# Not inside an .app bundle, so it would show under its raw executable name.
_APP_ALIASES = {"com.apple.Virtualization.VirtualMachine": "Virtual machine (Docker and the like)"}

_lock = threading.Lock()
_cache: tuple[float, dict] | None = None
_cpu_last: tuple[float, tuple[int, ...]] | None = None
_cpu_pct: float | None = None

if SUPPORTED:
    _libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    _libc.mach_host_self.restype = ctypes.c_uint
    _HOST = _libc.mach_host_self()


class _RusageV0(ctypes.Structure):  # <sys/resource.h> struct rusage_info_v0
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [
        (name, ctypes.c_uint64)
        for name in ("user_time", "system_time", "pkg_idle_wkups", "interrupt_wkups", "pageins",
                     "wired_size", "resident_size", "phys_footprint", "start_abstime", "exit_abstime")
    ]


def footprint(pid: int) -> int | None:
    """Bytes of memory `pid` is charged for, or None for a process we may not read (another
    user's, or one that just exited)."""
    info = _RusageV0()
    return info.phys_footprint if _libc.proc_pid_rusage(pid, 0, ctypes.byref(info)) == 0 else None


def _cpu_ticks() -> tuple[int, ...]:
    ticks = (ctypes.c_uint * 4)()  # user, system, idle, nice — summed over every core
    count = ctypes.c_uint(4)
    _libc.host_statistics(_HOST, 3, ctypes.byref(ticks), ctypes.byref(count))
    return tuple(ticks)


def busy_pct(before: tuple[int, ...], after: tuple[int, ...]) -> float:
    """Share of CPU time that was not idle between two tick samples, 0–100."""
    delta = [b - a for a, b in zip(before, after)]
    total = sum(delta)
    return round(100 * (1 - delta[2] / total), 1) if total > 0 else 0.0


def _cpu_busy() -> float | None:
    """Busy % since the previous call (the dashboard polls, so that is the last ~15 s). The very
    first call has nothing to compare with and waits a quarter second for a second sample."""
    global _cpu_last, _cpu_pct
    now, ticks = time.monotonic(), _cpu_ticks()
    if _cpu_last is None:
        time.sleep(0.25)
        _cpu_last, now, ticks = (now, ticks), time.monotonic(), _cpu_ticks()
    if now - _cpu_last[0] >= 0.2:
        _cpu_pct = busy_pct(_cpu_last[1], ticks)
        _cpu_last = (now, ticks)
    return _cpu_pct


def parse_vm_stat(text: str) -> dict[str, int]:
    """`vm_stat` output → bytes: app, wired, compressed, cached, used (= app + wired + compressed)."""
    page = int(re.search(r"page size of (\d+) bytes", text).group(1))
    pages = {m.group(1): int(m.group(2)) for m in re.finditer(r'^"?([^":\n]+)"?:\s+(\d+)\.', text, re.M)}
    app = (pages["Anonymous pages"] - pages["Pages purgeable"]) * page
    wired = pages["Pages wired down"] * page
    compressed = pages["Pages occupied by compressor"] * page
    cached = (pages["File-backed pages"] + pages["Pages purgeable"]) * page
    return {"app": app, "wired": wired, "compressed": compressed, "cached": cached, "used": app + wired + compressed}


def parse_swap(text: str) -> tuple[int, int]:
    """`sysctl -n vm.swapusage` ("total = 10240.00M  used = 8715.56M  free = …") → (used, total) bytes."""
    unit = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30}
    found = {m.group(1): int(float(m.group(2)) * unit[m.group(3)]) for m in re.finditer(r"(total|used) = ([\d.]+)([KMG])", text)}
    return found["used"], found["total"]


def _run(*argv: str) -> str:
    return subprocess.run(argv, capture_output=True, text=True, check=True).stdout


def _memory() -> dict:
    total, pressure, swap = _run("sysctl", "-n", "hw.memsize", "kern.memorystatus_vm_pressure_level", "vm.swapusage").splitlines()
    swap_used, swap_total = parse_swap(swap)
    return {
        "total": int(total),
        **parse_vm_stat(_run("vm_stat")),
        "swap_used": swap_used,
        "swap_total": swap_total,
        "pressure": _PRESSURE.get(int(pressure), "normal"),
    }


def _disk() -> dict:
    usage = shutil.disk_usage(Path.home())
    return {"total": usage.total, "free": usage.free}


def _processes() -> list[tuple[int, int, float, str]]:
    """(pid, parent pid, cpu %, command line) for every process on the machine."""
    rows = []
    for line in _run("ps", "-A", "-ww", "-o", "pid=,ppid=,%cpu=,command=").splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4:
            rows.append((int(parts[0]), int(parts[1]), float(parts[2]), parts[3]))
    return rows


def chat_of_daemon(command: str) -> str | None:
    """The chat id, when `command` is a pty_server daemon's command line. Only the first words are
    looked at: a chat's own agent carries loom's whole prompt in its arguments, and that prompt
    mentions pty_server too."""
    head = command.split(" ", 5)[:5]
    if "loom.core.pty_server" not in head:
        return None
    found = _CHAT_SOCKET.search(" ".join(head))
    return found.group(1) if found else None


def app_name(command: str) -> str:
    """"Google Chrome" for anything inside Google Chrome.app (helpers included); else the
    executable's own name."""
    bundle = re.match(r"(/.*?)\.app/", command)
    if bundle:
        return bundle.group(1).rsplit("/", 1)[-1]
    name = command.split(" ", 1)[0].rsplit("/", 1)[-1]
    return _APP_ALIASES.get(name, name)


def attribute(
    processes: list[tuple[int, int, float, str]],
    footprint_of: Callable[[int], int | None],
    server_pid: int,
    service_chat: Mapping[int, str] | None = None,
) -> dict:
    """Charge every readable process to a chat (its agent side, or its dev servers), to loom's
    other dev servers, or to its app. `service_chat` maps a dev-service pid to the chat it serves."""
    parent = {pid: ppid for pid, ppid, _, _ in processes}
    daemon_chat = {pid: chat for pid, _, _, command in processes if (chat := chat_of_daemon(command))}
    service_chat = service_chat or {}

    def owner(pid: int) -> tuple[str, str] | None:
        hops = 0
        while pid > 1 and hops < 64:  # 64: deeper than any real tree, and ends a parent loop
            if pid in daemon_chat:
                return ("agent", daemon_chat[pid])
            if pid in service_chat:
                return ("stack", service_chat[pid])
            if pid == server_pid:
                return ("server", "")
            pid, hops = parent.get(pid, 0), hops + 1
        return None

    def chat_row(chat: str, running: bool) -> dict:
        return {"chat_id": chat, "running": running, "mem": 0, "agent_mem": 0, "stack_mem": 0, "cpu_pct": 0.0, "procs": 0}

    chats: dict[str, dict] = {chat: chat_row(chat, True) for chat in daemon_chat.values()}
    servers = {"mem": 0, "procs": 0}
    apps: dict[str, dict] = {}
    for pid, _, cpu, command in processes:
        mem = footprint_of(pid)
        if mem is None:
            continue
        kind = owner(pid)
        if kind and pid != server_pid:
            where, chat = kind
            if where != "agent":
                servers["mem"] += mem
                servers["procs"] += 1
            if where == "server":
                continue
            # A stack can outlive its chat's agent: the chat still gets a row, marked not running.
            row = chats.setdefault(chat, chat_row(chat, False))
            row["agent_mem" if where == "agent" else "stack_mem"] += mem
            row["mem"] += mem
            row["procs"] += 1
            row["cpu_pct"] = round(row["cpu_pct"] + cpu, 1)
        else:
            app = apps.setdefault(app_name(command), {"name": app_name(command), "mem": 0, "procs": 0})
            app["mem"] += mem
            app["procs"] += 1
    by_mem = sorted(chats.values(), key=lambda row: -row["mem"])
    return {
        # `mem` here is the agent side only, so this line and dev_servers never count a byte twice.
        "chats": {"count": len(daemon_chat), "mem": sum(row["agent_mem"] for row in by_mem), "top": by_mem},
        "dev_servers": servers,
        "apps": sorted(apps.values(), key=lambda row: -row["mem"])[:_APPS_SHOWN],
    }


def snapshot(
    name_of: Callable[[str], str | None] | None = None,
    service_chat: Callable[[], Mapping[int, str]] | None = None,
) -> dict:
    """Everything the dashboard shows, measured at most once per `_TTL`. `name_of` turns a chat id
    into its title and `service_chat` says which dev-service pid serves which chat: the server
    passes loom's own lookups, so this module stays free of loom state."""
    global _cache
    if not SUPPORTED:
        return {"supported": False}
    with _lock:
        if _cache and time.monotonic() - _cache[0] < _TTL:
            return _cache[1]
        who = attribute(_processes(), footprint, os.getpid(), service_chat() if service_chat else None)
        for row in who["chats"]["top"]:
            row["name"] = name_of(row["chat_id"]) if name_of else None
        data = {
            "supported": True,
            "at": time.time(),
            "cpu": {"cores": os.cpu_count(), "busy_pct": _cpu_busy(), "load": [round(x, 2) for x in os.getloadavg()]},
            "memory": _memory(),
            "disk": _disk(),
            **who,
        }
        _cache = (time.monotonic(), data)
        return data
