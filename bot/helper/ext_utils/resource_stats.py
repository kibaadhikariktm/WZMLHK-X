"""Sample Linux cgroup limits when available, otherwise use OS counters."""
import asyncio
import os
from pathlib import Path
from time import monotonic, sleep

import psutil

ROOT = Path("/sys/fs/cgroup")
_lock = asyncio.Lock()
_last = None


def _read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def _groups(controller):
    paths = []
    for row in _read(Path("/proc/self/cgroup")).splitlines():
        fields = row.split(":", 2)
        if len(fields) != 3:
            continue
        _, names, path = fields
        if names and controller not in names.split(","):
            continue
        roots = [ROOT] if not names else [ROOT / n for n in {controller, names, ",".join(sorted(names.split(",")))}]
        for root in roots:
            current = root / path.lstrip("/") if ".." not in Path(path).parts else root
            while current != root:
                paths.append(current)
                current = current.parent
            paths.append(root)
    return list(dict.fromkeys(paths))


def _ram():
    host = psutil.virtual_memory()
    limit, percent = host.total, host.percent
    for group in _groups("memory"):
        for maximum, current in (("memory.max", "memory.current"),
                                 ("memory.limit_in_bytes", "memory.usage_in_bytes")):
            try:
                cap = int(_read(group / maximum))
                if 0 < cap <= limit:
                    used = int(_read(group / current))
                    if used >= 0:
                        limit, percent = cap, 100 * used / cap
            except ValueError:
                continue
    return round(percent, 1)


def _usage(group):
    for line in _read(group / "cpu.stat").splitlines():
        if line.startswith("usage_usec "):
            return int(line.split()[1]) / 1e6
    return int(_read(group / "cpuacct.usage")) / 1e9


def _cpu():
    try:
        cores = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        cores = os.cpu_count() or 1
    selected = None
    for group in _groups("cpu"):
        try:
            values = _read(group / "cpu.max").split()
            quota, period = values or [_read(group / "cpu.cfs_quota_us"),
                                       _read(group / "cpu.cfs_period_us")]
            capacity = int(quota) / int(period)
            if capacity > 0 and (selected is None or capacity < selected[0]):
                selected = capacity, group
        except (ValueError, ZeroDivisionError):
            continue
    if selected:
        capacity, group = selected
        for meter in dict.fromkeys([group, *_groups("cpuacct")]):
            try:
                start = _usage(meter)
                then = monotonic()
                sleep(0.25)
                delta = _usage(meter) - start
                elapsed = monotonic() - then
                if delta >= 0 and elapsed > 0:
                    return round(100 * delta / elapsed / min(cores, capacity), 1)
            except (ValueError, IndexError):
                continue
    return psutil.cpu_percent(interval=0.25)


def _sample(path):
    cpu = _cpu()
    disk = psutil.disk_usage(path)
    return cpu, _ram(), disk.free, round(100 * disk.free / disk.total, 1) if disk.total else 0


async def resource_snapshot(path):
    global _last
    async with _lock:
        if _last is None or _last[0] != path or monotonic() - _last[1] >= 1:
            sample = await asyncio.to_thread(_sample, path)
            _last = path, monotonic(), sample
        return _last[2]
