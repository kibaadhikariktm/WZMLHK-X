"""Bounded subprocesses for media operations (including thumbnail/probe jobs)."""
import asyncio
import os
import math
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from weakref import WeakKeyDictionary
from pathlib import Path
import json

from ...core.config_manager import Config

_GATES = WeakKeyDictionary()
_PROBE_GATES = WeakKeyDictionary()
_PROBE_CACHE = OrderedDict()
_MAX_PROBE_BYTES = 4 * 1024 * 1024
_MAX_ERROR_BYTES = 64 * 1024


def setting(name, default, low=1, high=64):
    try:
        return min(high, max(low, int(getattr(Config, name, default))))
    except (ValueError, TypeError):
        return default


def mp4_reencode_enabled(user_settings=None):
    """A personal True/False overrides the bot default; absence inherits it."""
    personal = (user_settings or {}).get("FFMPEG_MP4_REENCODE")
    if isinstance(personal, bool):
        return personal
    default = getattr(Config, "FFMPEG_MP4_REENCODE", True)
    return str(default).strip().lower() in ("true", "1", "yes", "on")


def h264_preset():
    """Resolve only supported libx264 presets; old/invalid configs stay safe."""
    value = getattr(Config, "FFMPEG_VIDEO_PRESET", "superfast")
    preset = value.strip().lower() if isinstance(value, str) else ""
    allowed = ("ultrafast", "superfast", "veryfast", "faster", "fast",
               "medium", "slow", "slower", "veryslow", "placebo")
    return preset if preset in allowed else "superfast"


def cpu_capacity():
    try:
        count = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        count = os.cpu_count() or 1
    for root in (Path("/sys/fs/cgroup"), Path("/sys/fs/cgroup/cpu"),
                 Path("/sys/fs/cgroup/cpu,cpuacct")):
        try:
            quota, period = (root / "cpu.max").read_text().split()
            if quota != "max":
                count = min(count, math.ceil(int(quota) / int(period)))
        except (OSError, ValueError, ZeroDivisionError):
            try:
                quota = int((root / "cpu.cfs_quota_us").read_text())
                period = int((root / "cpu.cfs_period_us").read_text())
                if quota > 0 and period > 0:
                    count = min(count, math.ceil(quota / period))
            except (OSError, ValueError):
                pass
    return max(1, count)


def command_for_media(command, *, custom=False):
    cmd = list(command)
    # Existing commands were constructed using host CPU numbers, which may
    # not belong to this container. Threads, not a fixed CPU mask, limit work.
    if cmd[:2] == ["taskset", "-c"]:
        cmd = cmd[3:]
    binary = os.path.basename(cmd[0])
    if binary == "ffprobe":
        return cmd[:-1] + ["-threads", str(min(setting("FFMPEG_THREADS", 1), cpu_capacity())), cmd[-1]]
    threads = min(setting("FFMPEG_THREADS", 1), cpu_capacity())
    filters = min(setting("FFMPEG_FILTER_THREADS", 1), cpu_capacity())
    flags = ["-nostdin"] if "-nostdin" not in cmd and "-stdin" not in cmd else []
    for name in ("-filter_threads", "-filter_complex_threads"):
        if name not in cmd:
            flags.extend((name, str(filters)))
    # Input and output are separate FFmpeg option groups. Built-in commands
    # have a single input/output; custom -ff commands retain explicit choices.
    if not custom:
        for i, arg in enumerate(cmd[:-1]):
            if arg in ("-threads", "-threads:v", "-threads:a"):
                cmd[i+1] = str(threads)
    if "-i" in cmd:
        pos = cmd.index("-i")
        if not any(x == "-threads" or x.startswith("-threads:") for x in cmd[1:pos]):
            cmd[pos:pos] = ["-threads", str(threads)]
        last_input = max(i for i, arg in enumerate(cmd) if arg == "-i")
        if not any(x == "-threads" or x.startswith("-threads:") for x in cmd[last_input+2:]):
            # Only auto-add an output option for known single-output commands;
            # arbitrary multi-output commands keep their explicit arguments.
            if not custom:
                cmd[-1:-1] = ["-threads", str(threads)]
    return cmd[:1] + flags + cmd[1:]


def _cancelled(listener):
    return listener is not None and getattr(listener, "is_cancelled", False)


class _Gate:
    def __init__(self, limit="FFMPEG_MAX_PARALLEL"):
        self.limit = limit
        self.active = 0
        self.condition = asyncio.Condition()

    @asynccontextmanager
    async def slot(self, listener):
        async with self.condition:
            while self.active >= setting(self.limit, 1, high=16):
                if _cancelled(listener):
                    raise asyncio.CancelledError
                try:
                    await asyncio.wait_for(self.condition.wait(), 0.25)
                except asyncio.TimeoutError:
                    pass
            if _cancelled(listener):
                raise asyncio.CancelledError
            self.active += 1
        try:
            yield
        finally:
            async with self.condition:
                self.active -= 1
                self.condition.notify_all()


async def _drain(stream, limit, callback=None, *, tail=False):
    data = bytearray()
    if callback:
        # Progress lines are tiny; drain oversized unexpected output too.
        pending = b""
        while chunk := await stream.read(16384):
            pending += chunk
            lines = pending.split(b"\n")
            pending = lines.pop()[-65536:]
            for line in lines:
                with suppress(ValueError, OverflowError, ZeroDivisionError):
                    callback(line.decode(errors="replace"))
        if pending:
            with suppress(ValueError, OverflowError, ZeroDivisionError):
                callback(pending.decode(errors="replace"))
    else:
        while chunk := await stream.read(16384):
            if tail:
                data.extend(chunk)
                if len(data) > limit:
                    del data[:-limit]
            elif len(data) + len(chunk) > limit:
                raise ValueError("Media process output exceeded its size limit")
            else:
                data.extend(chunk)
    return bytes(data)


async def run_media(command, *, timeout=None, listener=None, progress=None, custom=False):
    """Return stdout, stderr, code. Kill/reap children on timeout or cancellation."""
    loop = asyncio.get_running_loop()
    is_probe = os.path.basename(command[0]) == "ffprobe"
    gate = (_PROBE_GATES.setdefault(loop, _Gate("FFPROBE_MAX_PARALLEL"))
            if is_probe else _GATES.setdefault(loop, _Gate()))
    proc = None
    readers = []
    waiter = None
    try:
        async with gate.slot(listener):
            cmd = command_for_media(command, custom=custom)
            # Shield creation so cancellation cannot orphan a just-spawned child.
            spawn = asyncio.create_task(asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE))
            try:
                proc = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                proc = await spawn
                raise
            if listener is not None:
                listener.subproc = proc
            readers = [
                asyncio.create_task(_drain(proc.stdout, _MAX_PROBE_BYTES, progress)),
                asyncio.create_task(_drain(proc.stderr, _MAX_ERROR_BYTES, tail=True)),
            ]
            waiter = asyncio.create_task(proc.wait())
            deadline = loop.time() + timeout if timeout else None
            try:
                while not waiter.done() or not all(t.done() for t in readers):
                    if _cancelled(listener):
                        break
                    if deadline and loop.time() >= deadline:
                        raise asyncio.TimeoutError
                    for task in readers:
                        if task.done() and not task.cancelled() and task.exception():
                            raise task.exception()
                    pending = [t for t in [waiter, *readers] if not t.done()]
                    if pending:
                        await asyncio.wait(pending, timeout=0.2, return_when=asyncio.FIRST_COMPLETED)
                if _cancelled(listener):
                    return "", "Cancelled", -9
                out, err = await asyncio.gather(*readers)
                return out.decode(errors="replace").strip(), err.decode(errors="replace").strip(), await waiter
            finally:
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        proc.kill()
                # If an output reader failed, replace it with a drain so
                # asyncio's process wait cannot hang on a full pipe.
                for stream, task in zip((proc.stdout, proc.stderr), readers):
                    if task.done() and (task.cancelled() or task.exception()):
                        with suppress(Exception):
                            await _drain(stream, _MAX_ERROR_BYTES, tail=True)
                if readers:
                    await asyncio.gather(*readers, return_exceptions=True)
                await proc.wait()
    except asyncio.CancelledError:
        if _cancelled(listener):
            return "", "Cancelled", -9
        raise
    finally:
        # Also covers cancellation during subprocess creation.
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            if not readers:
                await proc.communicate()
            await proc.wait()


async def probe(path):
    """Cache only successful probe data, keyed by file identity and changes."""
    try:
        st = os.stat(path)
        key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    except OSError:
        key = None
    count = setting("FFPROBE_CACHE_SIZE", 32, low=0, high=128)
    while len(_PROBE_CACHE) > count:
        _PROBE_CACHE.popitem(last=False)
    if count and key in _PROBE_CACHE:
        _PROBE_CACHE.move_to_end(key)
        return _PROBE_CACHE[key]
    try:
        out, _, code = await run_media(["ffprobe", "-hide_banner", "-loglevel", "error",
            "-print_format", "json", "-show_format", "-show_streams", str(path)], timeout=60)
        if code or not out:
            return None
        data = json.loads(out)
        if not isinstance(data, dict):
            return None
        # Do not retain huge metadata objects in a long-running process.
        if key is not None and count and len(out) <= 65536:
            _PROBE_CACHE[key] = data
            _PROBE_CACHE.move_to_end(key)
            while len(_PROBE_CACHE) > count:
                _PROBE_CACHE.popitem(last=False)
        return data
    except (OSError, ValueError, asyncio.TimeoutError):
        return None
